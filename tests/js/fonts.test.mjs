// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Entity and device IDs read in the UI font (the owner: "I still see a fixed-width font for the entity ID, why?").
// Monospace is kept only for raw JSON, diffs, the troubleshooting dump and the pairing code.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const css = readFileSync(new URL("../../src/homespeak/core/ui/style.css", import.meta.url), "utf8")
  .replace(/\/\*[\s\S]*?\*\//g, "");
const rules = [...css.matchAll(/([^{}]+)\{([^}]*)\}/g)].map((m) => ({ sel: m[1].trim(), body: m[2] }));
const MONO_OK = new Set([".preview-fallback", ".json-textarea", ".pair-code", ".pair-code-big",
  ".conv-json"]);          // a turn's raw tool arguments, results and row (Conversations)

test("monospace is used only by the raw editors, troubleshooting dump and pairing code", () => {
  const mono = rules.filter((r) => /monospace/.test(r.body)).map((r) => r.sel);
  assert.ok(mono.length > 0);
  for (const sel of mono) assert.ok(MONO_OK.has(sel), `unexpected monospace rule: ${sel}`);
});

test("code, .mono, picker ids and plain textareas inherit the UI font", () => {
  const inherit = (sel) => rules.some((r) => r.sel.split(",").map((s) => s.trim()).includes(sel)
    && /font(-family)?:\s*inherit/.test(r.body));
  for (const sel of ["code", ".mono", "textarea"]) assert.ok(inherit(sel), `${sel} should inherit the UI font`);
  const id = rules.find((r) => r.sel === ".combo-opt .combo-id");
  assert.ok(id && !/font-family/.test(id.body) && /var\(--muted\)/.test(id.body));
});
