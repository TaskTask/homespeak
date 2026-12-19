// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The entity picker (src/homespeak/core/ui/combo.js) and the inline save controls (unsaved.js).
import assert from "node:assert/strict";
import { test } from "node:test";
import { comboItems } from "../../src/homespeak/core/ui/combo.js";
import { anyUnsaved, clearUnsaved, saveControls, setUnsaved } from "../../src/homespeak/core/ui/unsaved.js";

const OPTS = [
  { value: "light.left_lamp", label: "Left Lamp" },
  { value: "light.right_lamp", label: "Right Lamp" },
  { value: "switch.tree", label: "Christmas Tree" },
];

test("opening a filled-in picker shows every option, not just the one already in the box", () => {
  assert.deepEqual(comboItems(OPTS, "light.left_lamp", false), OPTS);
});

test("typing narrows by entity id or name, every word", () => {
  assert.deepEqual(comboItems(OPTS, "lamp", true).map((o) => o.value), ["light.left_lamp", "light.right_lamp"]);
  assert.deepEqual(comboItems(OPTS, "christmas", true).map((o) => o.value), ["switch.tree"]);
  assert.deepEqual(comboItems(OPTS, "right lamp", true).map((o) => o.value), ["light.right_lamp"]);
  assert.deepEqual(comboItems(OPTS, "  ", true), OPTS);
  assert.deepEqual(comboItems(OPTS, "fan", true), []);
});

function fakeH(tag, attrs = {}, ...kids) {
  const el = { tag, attrs, kids, hidden: !!attrs.hidden, disabled: false, isConnected: true, cls: new Set(),
    classList: { toggle(c, on) { if (on) el.cls.add(c); else el.cls.delete(c); } } };
  return el;
}

test("Save is disabled with no note until a change, then enabled with Unsaved changes beside it", () => {
  const c = saveControls({ h: fakeH, onSave: () => {}, onDiscard: () => {} });
  const box = c.render();
  const [note, discard, save] = box.kids;
  assert.equal(note.hidden, true);
  assert.equal(discard.hidden, true);
  assert.equal(save.disabled, true);
  const second = c.render();
  c.set(true);
  for (const b of [box, second]) {
    assert.equal(b.kids[0].hidden, false);
    assert.equal(b.kids[2].disabled, false);
    assert.ok(b.kids[2].cls.has("primary"));
  }
  c.busy(true);
  assert.equal(save.disabled, true);
  c.busy(false);
  c.set(false);
  assert.equal(note.hidden, true);
  assert.equal(save.disabled, true);
});

test("unsaved keys drive the leave-page question", () => {
  setUnsaved("agent:ruby", true);
  setUnsaved("device:x", true);
  assert.ok(anyUnsaved("agent:"));
  clearUnsaved("agent:");
  assert.ok(!anyUnsaved("agent:"));
  assert.ok(anyUnsaved());
  setUnsaved("device:x", false);
  assert.ok(!anyUnsaved());
});
