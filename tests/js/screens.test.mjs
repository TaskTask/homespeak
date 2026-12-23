// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The Screen Designer's page type change (src/homespeak/core/ui/screens.js): what a page keeps when its type
// changes, what it lists as dropped (the page asks before dropping anything), and that the result is a page the
// server accepts (tests/test_screens.py checks the server side). Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";
import { PAGE_TYPE_FIELDS, changePageType } from "../../src/homespeak/core/ui/screens.js";

function house() {
  return {
    default_page: "home",
    pages: [
      { id: "home", type: "grid", title: "Home", hidden: false, items: [
        { entity: "light.lamp", name: "Lamp", icon: "mdi:lamp" },
        { entity: "delete" },
        { entity: "sensor.bedroom_temp", name: "Temp" },
        { entity: "climate.bedroom", name: "Heat" },
        { entity: "navigate.lab", name: "Lab", icon: "mdi:flask" },
        { entity: "switch.mic", name: "Mute", action: "mute" },
      ] },
      { id: "lab", type: "data", title: "Lab", hidden: true, up_icon: "mdi:arrow-left", layout: "columns", sections: [
        { type: "stats", title: "Power", entities: [{ entity: "sensor.power", name: "Power", unit: "W",
          thresholds: { warn: 100 } }] },
        { type: "status", title: "Doors", entities: [{ entity: "binary_sensor.front", name: "Front" }] },
        { type: "trend", title: "Trend", entity: "sensor.power", name: "Power history" },
        { type: "alerts", title: "Alerts", rules: [{ entity: "binary_sensor.leak", state: "on", title: "Leak" }],
          footer: ["check the basement"] },
      ] },
      { id: "climate", type: "thermo", title: "Climate", hidden: false, entity: "climate.bedroom",
        modes: ["off", "heat"] },
      { id: "door", type: "doorbell", title: "Door", hidden: false, doorbell: "binary_sensor.doorbell",
        camera: "camera.front", timeout: 25, popup: "always" },
    ],
  };
}

// Only the fields the new type allows (what the server's strict check wants).
function assertShape(page) {
  const allowed = new Set(["id", "type", "title", "hidden", "up_icon", ...PAGE_TYPE_FIELDS[page.type]]);
  for (const key of Object.keys(page)) assert.ok(allowed.has(key), `${page.type} page has ${key}`);
}

test("grid to entities keeps every tile as it is and drops nothing", () => {
  const doc = house();
  const before = JSON.stringify(doc);
  const { page, dropped, notes, defaultPage } = changePageType(doc.pages[0], "entities", doc);
  assert.equal(JSON.stringify(doc), before, "the doc is not changed in place");
  assert.equal(page.id, "home");
  assert.equal(page.type, "entities");
  assert.equal(page.title, "Home");
  assert.deepEqual(page.items, doc.pages[0].items);
  assert.deepEqual(dropped, []);
  assert.deepEqual(notes, []);
  assert.equal(defaultPage, "home");
  assertShape(page);
});

test("grid to data sorts sensors into stats and the rest into status, and lists the links and tile extras", () => {
  const doc = house();
  const { page, dropped } = changePageType(doc.pages[0], "data", doc);
  assertShape(page);
  assert.equal(page.id, "home");
  assert.equal(page.layout, "top-bottom");
  assert.deepEqual(page.sections.map((s) => s.type), ["stats", "status"]);
  assert.deepEqual(page.sections[0].entities.map((e) => e.entity), ["sensor.bedroom_temp"]);
  assert.deepEqual(page.sections[1].entities.map((e) => e.entity), ["light.lamp", "climate.bedroom", "switch.mic"]);
  assert.equal(page.sections[1].entities[0].name, "Lamp");
  assert.ok(dropped.some((d) => d.startsWith("Links to other pages") && d.includes("navigate.lab")));
  assert.ok(dropped.some((d) => d.includes("1 blank spacer tile")));
  assert.ok(dropped.some((d) => d.startsWith("Tile icons")));
  assert.ok(dropped.some((d) => d.includes("mute")));
});

test("grid to thermostat keeps the climate entity and names everything else it drops", () => {
  const doc = house();
  const { page, dropped, notes } = changePageType(doc.pages[0], "thermo", doc);
  assertShape(page);
  assert.equal(page.entity, "climate.bedroom");
  assert.ok(Array.isArray(page.modes) && page.modes.length);
  const lost = dropped.find((d) => d.startsWith("Entities a thermostat can't show"));
  assert.ok(lost.includes("Lamp (light.lamp)") && lost.includes("sensor.bedroom_temp") && !lost.includes("climate."));
  assert.deepEqual(notes, []);
});

test("a hidden data page keeps hidden and its back icon, and its entities become tiles", () => {
  const doc = house();
  const { page, dropped } = changePageType(doc.pages[1], "grid", doc);
  assertShape(page);
  assert.equal(page.hidden, true);
  assert.equal(page.up_icon, "mdi:arrow-left");
  assert.deepEqual(page.items.map((i) => i.entity), ["sensor.power", "binary_sensor.front"]);
  assert.ok(dropped.some((d) => d.startsWith("Alert rules (1)")));
  assert.ok(dropped.some((d) => d.includes("layout columns") && d.includes("thresholds")));
});

test("a thermostat to a grid keeps the climate entity as a tile and drops the modes", () => {
  const doc = house();
  const { page, dropped } = changePageType(doc.pages[2], "grid", doc);
  assertShape(page);
  assert.deepEqual(page.items, [{ entity: "climate.bedroom", name: "Climate" }]);
  assert.deepEqual(dropped, ["HVAC modes: off, heat"]);
});

test("the default page turned into a doorbell hands the default on and loses hidden; links are noted", () => {
  const doc = house();
  doc.pages[1].items = undefined;
  doc.pages.push({ id: "more", type: "grid", title: "More", hidden: false, items: [{ entity: "navigate.home" }] });
  const { page, dropped, notes, defaultPage } = changePageType(doc.pages[0], "doorbell", doc);
  assertShape(page);
  assert.equal(page.id, "home");
  assert.equal(page.camera, "camera.front_door");          // no camera on the page: a placeholder, and a note
  assert.equal(page.doorbell, "binary_sensor.doorbell");
  assert.equal(defaultPage, "lab");
  assert.ok(dropped.some((d) => d.startsWith("Default page") && d.includes("lab")));
  assert.ok(notes.some((n) => n.includes("Pick the camera")));
  assert.ok(notes.some((n) => n.includes("1 page links here")));

  const hidden = changePageType(doc.pages[1], "doorbell", doc);
  assert.equal(hidden.page.hidden, false);
  assert.equal(hidden.page.up_icon, undefined);
  assert.ok(hidden.dropped.some((d) => d.startsWith("Hidden from carousel")));
  assert.ok(hidden.dropped.some((d) => d.includes("mdi:arrow-left")));
});

test("a doorbell to a grid keeps its two entities and lists the popup settings", () => {
  const doc = house();
  const { page, dropped } = changePageType(doc.pages[3], "grid", doc);
  assertShape(page);
  assert.deepEqual(page.items.map((i) => i.entity), ["binary_sensor.doorbell", "camera.front"]);
  assert.ok(dropped.some((d) => d.startsWith("Doorbell popup settings: always") && d.includes("25 s")));
});

test("a page with nothing the new type can show gets a placeholder and a note, never an empty page", () => {
  const doc = house();
  const menu = { id: "menu", type: "grid", title: "Menu", hidden: false, items: [{ entity: "navigate.lab", name: "Lab" }] };
  const { page, dropped, notes } = changePageType(menu, "data", doc);
  assertShape(page);
  assert.equal(page.sections.length, 1);
  assert.ok(notes.some((n) => n.includes("placeholder")));
  assert.deepEqual(dropped, ["Links to other pages: Lab (navigate.lab)"]);
  const thermo = changePageType(doc.pages[3], "thermo", doc);
  assert.equal(thermo.page.entity, "climate.example");
  assert.ok(thermo.notes.some((n) => n.includes("climate entity")));
});

test("every type converts to every other type in a shape that type allows", () => {
  const types = Object.keys(PAGE_TYPE_FIELDS);
  const doc = house();
  for (const src of doc.pages) {
    for (const t of types) {
      const { page } = changePageType(src, t, doc);
      assert.equal(page.id, src.id);
      assert.equal(page.type, t);
      assertShape(page);
    }
  }
  assert.throws(() => changePageType(doc.pages[0], "media", doc), /unknown page type/);
});

test("a new page's id is made from its title; one Buttons type replaces Home and Tile Grid", async () => {
  const { createBlankPage, TYPE_LABELS } = await import("../../src/homespeak/core/ui/screens.js");
  assert.deepEqual(Object.values(TYPE_LABELS), ["Buttons", "List", "Thermostat", "Dashboard", "Doorbell camera"]);
  const pages = [];
  const first = createBlankPage({ type: "grid", defaultTitle: "Home" }, pages);
  assert.equal(first.id, "home");
  assert.equal(first.title, "Home");
  pages.push(first);
  const second = createBlankPage({ type: "grid", defaultTitle: "Home" }, pages);
  assert.deepEqual([second.id, second.title], ["buttons", "Buttons"]);
  pages.push({ id: "climate" });
  assert.equal(createBlankPage({ type: "thermo", defaultTitle: "Climate" }, pages).id, "climate-2");
});

test("otherEntityUses finds a row's entity in alert rules and other sections on any data page, not the row itself", async () => {
  const { otherEntityUses } = await import("../../src/homespeak/core/ui/screens.js");
  const row = { entity: "binary_sensor.nas", name: "NAS" };
  const doc = { pages: [
    { id: "a", type: "data", title: "Servers", sections: [
      { type: "status", title: "Services", entities: [{ entity: "sensor.x", name: "X" }, row] },
      { type: "stats", entities: [{ entity: "binary_sensor.nas", name: "NAS again" }] },
    ] },
    { id: "b", type: "data", title: "Problems", sections: [
      { type: "alerts", title: "Alerts", rules: [
        { entity: "binary_sensor.nas", state: "off", title: "NAS not mounted" },
        { entity: "sensor.x", state: "off", title: "X down" },
      ] },
    ] },
    { id: "c", type: "grid", title: "Home", items: [{ entity: "binary_sensor.nas" }] },
  ] };
  const uses = otherEntityUses(doc, "binary_sensor.nas", row);
  assert.deepEqual(uses.map((u) => u.where), ["NAS again (Servers, stats)", 'Alert "NAS not mounted" (Problems, Alerts)']);
  assert.deepEqual(otherEntityUses(doc, ""), []);
  assert.equal(uses[1].list, doc.pages[1].sections[0].rules, "a use carries the list it is in");
  assert.ok(!uses.some((u) => u.item === doc.pages[2].items[0]), "grid tiles are not data rows");
});

test("a collapsed section's header summary, its unsaved check and the section an error names", async () => {
  const { sectionSummary, sectionChanged, sectionInError } = await import("../../src/homespeak/core/ui/screens.js");
  assert.equal(sectionSummary({ type: "status", entities: [{}, {}, {}] }), "3 rows");
  assert.equal(sectionSummary({ type: "stats", entities: [{}] }), "1 row");
  assert.equal(sectionSummary({ type: "alerts", rules: [{}, {}] }), "2 rules");
  assert.equal(sectionSummary({ type: "trend", entity: "sensor.ping", name: "Ping" }), "Ping");

  const saved = { pages: [{ id: "lab", type: "data", sections: [{ type: "status", title: "S", entities: [{ entity: "a", name: "A" }] }] }] };
  const same = { entities: [{ name: "A", entity: "a" }], title: "S", type: "status" };   // other key order
  assert.equal(sectionChanged(saved, "lab", 0, same), false);
  assert.equal(sectionChanged(saved, "lab", 0, { ...same, title: "T" }), true);
  assert.equal(sectionChanged(saved, "lab", 1, same), true, "a section the saved page hasn't got is unsaved");
  assert.equal(sectionChanged(saved, "new", 0, same), true);
  assert.equal(sectionChanged(null, "lab", 0, { title: "x" }), false, "nothing saved: nothing to compare");

  assert.deepEqual(sectionInError("pages[2] (lab).sections[1].entities[0].entity must be an entity id"), { page: 2, section: 1 });
  assert.deepEqual(sectionInError("pages[0].sections[3].rules[1].when: template does not compile"), { page: 0, section: 3 });
  assert.equal(sectionInError("board must be one of ..."), null);
});

test("a thermostat's button to another page is kept as it is and listed when the type changes", () => {
  const doc = house();
  doc.pages[2] = { ...doc.pages[2], hidden: true, nav: { entity: "navigate.lab", icon: "mdi:flask" } };
  assertShape(doc.pages[2]);
  const same = changePageType(doc.pages[2], "thermo", doc);
  assert.deepEqual(same.page.nav, { entity: "navigate.lab", icon: "mdi:flask" });
  const { page, dropped } = changePageType(doc.pages[2], "grid", doc);
  assertShape(page);
  assert.equal(page.nav, undefined);
  assert.ok(dropped.includes("Button to another page: Lab"));
});

test("only a hidden thermostat's nav counts as a link to its target (a swiped one is not drawn)", () => {
  const doc = house();
  const spare = { id: "spare", type: "grid", title: "Spare", hidden: true, items: [{ entity: "light.a" }] };
  doc.pages.push(spare);
  doc.pages[2] = { ...doc.pages[2], hidden: false, nav: { entity: "navigate.spare" } };
  assert.ok(!changePageType(spare, "doorbell", doc).notes.some((n) => n.includes("link")));
  doc.pages[2].hidden = true;
  assert.ok(changePageType(spare, "doorbell", doc).notes.some((n) => n.startsWith("1 page links here")));
});

test("page groups keep only hidden, existing, non-doorbell pages, each once, in groups of two or more", async () => {
  const { cleanPageGroups } = await import("../../src/homespeak/core/ui/screens.js");
  const doc = house();
  doc.pages.push({ id: "t1", type: "thermo", title: "T1", hidden: true, entity: "climate.a" },
    { id: "t2", type: "thermo", title: "T2", hidden: true, entity: "climate.b" });
  doc.page_groups = [["t1", "gone", "t2", "home", "door"], ["t2", "lab"], ["lab"]];
  assert.deepEqual(cleanPageGroups(doc), [["t1", "t2"]]);
  doc.pages.find((p) => p.id === "t2").hidden = false;
  assert.deepEqual(cleanPageGroups(doc), []);
  assert.deepEqual(cleanPageGroups({ pages: [] }), []);
});
