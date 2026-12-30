// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// What a device can do, on the page (src/homespeak/core/ui/caps.js, D124). Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";
import { can, capsFacts, keptNote, shown, unconfirmed, unconfirmedNote, whyNot } from "../../src/homespeak/core/ui/caps.js";

const e = (state, extra = {}) => ({ state, value: state === "yes", source: "declared", why: "", from: "its hello",
  label: extra.label || "X", note: "", ...extra });

test("hidden when the device can't, shown when it can or nobody knows yet", () => {
  const dev = { caps: { "screen.photo": e("yes"), "sensor.light": e("no", { why: "hardware" }),
    "screen.layout": e("no", { why: "firmware" }), media: e("no", { why: "off", source: "off" }),
    "screen.swipe": e("unknown", { source: "inferred" }) } };
  assert.equal(shown(dev, "screen.photo"), true);
  assert.equal(shown(dev, "sensor.light"), false);
  assert.equal(shown(dev, "screen.layout"), false);   // a firmware gap is hidden too (Ryan, Dec 23)
  assert.equal(shown(dev, "media"), false);
  assert.equal(shown(dev, "screen.swipe"), true);
  assert.equal(unconfirmed(dev, "screen.swipe"), true);
  // a page from before caps, or a name this page doesn't know: never hidden
  assert.equal(shown({}, "screen.photo"), true);
  assert.equal(can({ caps: {} }, "new.thing").state, "unknown");
});

test("the device page's list: has, lacks with why, off, unknown; roles and the missing side left out", () => {
  const caps = {
    voice: e("yes", { source: "role" }), display: e("no", { why: "hardware", source: "role" }),
    speaker: e("yes", { label: "Speaker" }),
    "screen.size": e("yes", { value: { w: 800, h: 480 }, label: "Screen size" }),
    ota: e("yes", { value: "homespeak", source: "inferred", from: "from its board" }),
    media: e("no", { why: "firmware", label: "Plays music" }),
    notices: e("no", { why: "off", source: "off", label: "Alerts on its light ring" }),
    "screen.photo": e("no", { why: "hardware", source: "role", label: "Photo screensaver" }),
    "sensor.light": e("unknown", { source: "inferred", label: "Light sensor" }),
  };
  const f = capsFacts(caps);
  assert.deepEqual(f.has.map((i) => i.text), ["Speaker", "800×480 screen", "Firmware updates from Homespeak"]);
  assert.equal(f.has[2].from, "from its board");
  assert.deepEqual(f.lacks.map((i) => i.text), ["Plays music (needs newer firmware)"]);
  assert.deepEqual(f.off.map((i) => i.text), ["Alerts on its light ring"]);
  assert.deepEqual(f.unknown.map((i) => i.text), ["Light sensor"]);
  assert.deepEqual(capsFacts(undefined), { has: [], lacks: [], off: [], unknown: [] });
});

// A tiny h(): {tag, attrs, kids} trees, enough to read the text and press a button.
const h = (tag, attrs = {}, ...kids) => ({ tag, attrs: attrs || {}, kids: kids.flat().filter((k) => k != null && k !== false) });
const text = (n) => (typeof n === "string" ? n : n.kids.map(text).join(""));
const find = (n, tag) => (typeof n === "string" ? null : n.tag === tag ? n : n.kids.map((k) => find(k, tag)).find(Boolean) || null);

test("a setting the device can't use is kept, said so, with Remove", () => {
  const dev = { name: "Bedroom", caps: { "screen.photo": e("no", { why: "firmware", label: "Photo screensaver" }) } };
  let removed = 0;
  const note = keptNote({ h, dev, name: "screen.photo", what: "Photos when idle", instead: "shows the clock",
    onRemove: () => { removed += 1; } });
  assert.equal(text(note), "Photos when idle is set, but Bedroom can't use it: its firmware doesn't support it yet, so it shows the clock.Remove");
  find(note, "button").attrs.onclick();
  assert.equal(removed, 1);
  assert.equal(whyNot({ caps: { media: e("no", { why: "off" }) } }, "media"), "it's switched off for this device");
  assert.equal(whyNot({ caps: { media: e("no", { why: "hardware" }) } }, "media"), "its hardware can't do it");
});

test("the not-confirmed note only for unknown", () => {
  assert.equal(unconfirmedNote({ h, dev: { caps: { "screen.photo": e("yes") } }, name: "screen.photo" }), null);
  const note = unconfirmedNote({ h, dev: { caps: { "screen.photo": e("unknown") } }, name: "screen.photo" });
  assert.match(text(note), /Not confirmed yet/);
});

test("the preview draws a board it knows, else the one nearest the size the screen said (the Pi app)", async () => {
  const { previewBoard } = await import("../../src/homespeak/core/ui/screens.js");
  assert.equal(previewBoard("crowpanel-7", { w: 1280, h: 800 }), "crowpanel-7");   // its own board wins
  assert.equal(previewBoard("rpi", { w: 1280, h: 800 }), "waveshare-7b");
  assert.equal(previewBoard("rpi", { w: 800, h: 480 }), "sunton-4.3");
  assert.equal(previewBoard("", { w: 1024, h: 600 }), "waveshare-7b");            // a file without a board
  assert.equal(previewBoard("", null), "sunton-4.3");
  assert.equal(previewBoard("rpi", { w: 0, h: 0 }), "sunton-4.3");
  assert.equal(previewBoard("rpi-hdmi-1024x600", null), "rpi-hdmi-1024x600");   // the Pi screen app's own preview
});

test("the icon set: what the screen said, else its board; a subset screen flags icons it can't draw", async () => {
  const { iconSet, iconMissing } = await import("../../src/homespeak/core/ui/caps.js");
  const said = (value) => ({ caps: { "screen.icons": e("yes", { value }) } });
  // the file's board, as the save checks it, even just changed in the editor
  assert.equal(iconSet(said("full"), "crowpanel-7"), "subset");
  assert.equal(iconSet(said("subset"), "sunton-4.3"), "full");
  assert.equal(iconSet({}, "crowpanel-7"), "subset");
  assert.equal(iconSet({}, "waveshare-7b"), "full");
  assert.equal(iconSet(said("subset"), ""), "subset");                 // no board in the file: what its caps say
  assert.equal(iconSet({}, ""), "full");
  const names = new Set(["mdi:lamp", "mdi:fan"]);
  assert.equal(iconMissing("mdi:lamp", names), false);
  assert.equal(iconMissing("lamp", names), false);                     // the save takes it without mdi: too
  assert.equal(iconMissing("mdi:alien", names), true);
  assert.equal(iconMissing("", names), false);                         // Automatic
  assert.equal(iconMissing("{{ icon }}", names), false);               // a template: the save doesn't check it
  assert.equal(iconMissing("mdi:alien", null), false);                 // the list not loaded yet: say nothing
});
