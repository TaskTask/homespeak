// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Voice access page logic (src/homespeak/core/ui/voiceaccess-model.js): filters, grouping, the draft.
import { test } from "node:test";
import assert from "node:assert/strict";
import { deviceState, group, kindOf, makeDraft, matches, missingSummary, safetyNote, splitNames } from "../../src/homespeak/core/ui/voiceaccess-model.js";

const ent = (entity_id, more = {}) => ({ entity_id, domain: entity_id.split(".")[0], name: entity_id.split(".")[1].replace(/_/g, " "),
  area_id: "", device_id: "", on: false, names: [], aliases: [], security: "", hidden: false, category: "", missing: false, in_ha: true, ...more });

const DATA = {
  areas: [{ id: "kitchen", name: "Kitchen" }, { id: "bedroom", name: "Bedroom" }],
  devices: [{ id: "d1", name: "Island pendant" }, { id: "d2", name: "Bed lamp" }],
  entities: [
    ent("light.kitchen_main", { area_id: "kitchen", missing: true }),
    ent("light.island", { area_id: "kitchen", device_id: "d1", missing: true }),
    ent("sensor.island_power", { area_id: "kitchen", device_id: "d1" }),
    ent("switch.island_led", { area_id: "kitchen", device_id: "d1", category: "config" }),
    ent("media_player.kitchen", { area_id: "kitchen", on: true, names: ["kitchen speaker"] }),
    ent("light.bed_lamp", { area_id: "bedroom", device_id: "d2", on: true }),
    ent("lock.front_door", { security: "lock" }),
  ],
  missing: ["light.island", "light.kitchen_main"],
};

test("kinds, safety notes and names", () => {
  assert.equal(kindOf(ent("lock.x", { security: "lock" })), "security");
  assert.equal(kindOf(ent("cover.garage", { security: "garage" })), "security");
  assert.equal(kindOf(ent("light.x")), "light");
  assert.equal(kindOf(ent("vacuum.x")), "other");
  assert.match(safetyNote("lock"), /never unlock/);
  assert.match(safetyNote("garage"), /never open/);
  assert.equal(safetyNote(""), "");
  assert.deepEqual(splitNames(" a, b ,A,,  c  d "), ["a", "b", "c d"]);
});

test("filters: words, kinds, on/off/missing, settings entities hidden unless asked", () => {
  const e = DATA.entities;
  assert.ok(matches(e[0], { text: "kitchen main" }));
  assert.ok(!matches(e[0], { text: "bedroom" }));
  assert.ok(matches(e[4], { text: "speaker" }));                    // spoken names are searched
  assert.ok(!matches(e[3], {}));                                      // a config entity, off
  assert.ok(matches(e[3], { extras: true }));
  assert.ok(matches(e[6], { kinds: new Set(["security"]) }) && !matches(e[0], { kinds: new Set(["security"]) }));
  assert.ok(matches(e[0], { show: "missing" }) && !matches(e[4], { show: "missing" }));
  assert.ok(matches(e[4], { show: "on" }) && !matches(e[0], { show: "on" }));
});

test("grouped by area, devices with one entity flattened, No area last", () => {
  const g = group(DATA);
  assert.deepEqual(g.map((a) => a.name), ["Bedroom", "Kitchen", "No area"]);
  const kitchen = g[1];
  assert.equal(kitchen.total, 4);
  assert.equal(kitchen.on, 1);
  assert.deepEqual(kitchen.devices.map((d) => d.name), ["Island pendant"]);
  assert.deepEqual(kitchen.devices[0].entities.map((x) => x.entity_id), ["light.island", "sensor.island_power"]);
  assert.deepEqual(g[0].loose.map((x) => x.entity_id), ["light.bed_lamp"]);   // the one-entity device
});

test("the draft: toggles, spoken names, and what Save sends", () => {
  const d = makeDraft();
  const [main, island, , , speaker, lamp] = DATA.entities;
  d.setOn(main, true);
  d.setOn(lamp, false);
  assert.equal(d.size, 2);
  d.setOn(lamp, true);                                          // back to how it was: no change
  assert.equal(d.size, 1);
  d.setNames(speaker, ["kitchen speaker", "kitchen hub"]);
  d.setNames(main, ["kitchen lights"]);
  assert.deepEqual(d.changes(), [
    { entity_id: "light.kitchen_main", on: true, names: ["kitchen lights"] },
    { entity_id: "media_player.kitchen", on: true, names: ["kitchen speaker", "kitchen hub"] },
  ]);
  d.setNames(speaker, ["kitchen speaker"]);                     // back to the saved names
  assert.equal(d.size, 1);
  assert.equal(deviceState([island, main], d), "mixed");
  d.setOn(island, true);
  assert.equal(deviceState([island, main], d), "on");
  assert.equal(group(DATA, { draft: d })[1].on, 3);
  d.clear();
  assert.equal(d.size, 0);
});

test("the missing hint in words", () => {
  assert.equal(missingSummary(DATA), "2 lights in rooms voice already uses aren't on for voice.");
  assert.equal(missingSummary({ ...DATA, missing: ["light.island"] }), "A light in rooms voice already uses isn't on for voice.");
  assert.equal(missingSummary({ entities: [ent("light.a"), ent("switch.b"), ent("cover.c")], missing: ["light.a", "switch.b", "cover.c"] }),
    "A light, a switch and a shade or cover in rooms voice already uses aren't on for voice.");
  assert.equal(missingSummary({ ...DATA, missing: [] }), "");
});
