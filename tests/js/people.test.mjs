// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Settings > People's pure helpers (src/homespeak/core/ui/people.js).
import assert from "node:assert/strict";
import { test } from "node:test";
import { keyFromName, personBody, personFacts, splitList } from "../../src/homespeak/core/ui/people.js";

test("a new person's key comes from their name, and isn't one already taken", () => {
  assert.equal(keyFromName("Alex"), "alex");
  assert.equal(keyFromName("Zoë Smith"), "zoe_smith");
  assert.equal(keyFromName("  "), "person");
  assert.equal(keyFromName("Alex", ["alex", "alex_2"]), "alex_3");
});

test("lists are split on commas and lines, trimmed, each once", () => {
  assert.deepEqual(splitList("dad, Pops,\n dad ,"), ["dad", "Pops"]);
  assert.deepEqual(splitList(""), []);
});

test("what the form sends", () => {
  assert.deepEqual(personBody({ say: " Sam ", aliases: "sammy", role: "kid", notify: "", platform: "android", logins: "sam@example.com, sam" }),
    { say: "Sam", aliases: ["sammy"], role: "kid", phone: { notify: "", platform: "android" }, logins: ["sam@example.com", "sam"] });
});

test("the line under a person's name", () => {
  const p = { key: "alex", say: "Alex", role: "adult", logins: ["alex"], phone: { notify: "mobile_app_a", platform: "ios" }, calendars: ["your calendar"] };
  assert.equal(personFacts(p, null), "Voice not learned yet · signs in as alex · phone: iPhone · owns your calendar");
  const e = { prints: [{ at: 5, via: "voice:nightstand" }] };
  assert.equal(personFacts({ say: "Sam", role: "kid", phone: { notify: "" } }, e, { when: () => "Dec 17", where: (v) => `on ${v.slice(6)}` }),
    "Voice learned Dec 17 on nightstand · no phone · Kid");
});
