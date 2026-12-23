// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// What a device can do, on the page (src/homespeak/core/ui/caps.js, D124). Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";
import { can, capsFacts, shown, unconfirmed } from "../../src/homespeak/core/ui/caps.js";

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
