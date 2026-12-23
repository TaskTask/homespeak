// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import { test } from "node:test";
import assert from "node:assert/strict";
import { costText, money, monthName, personName, rangeFor, shares } from "../../src/homespeak/core/ui/reports.js";
import { SECTIONS, renderSubnav, sectionOf } from "../../src/homespeak/core/ui/sections.js";

test("money shows cents, and more places under a cent", () => {
  assert.equal(money(0), "$0");
  assert.equal(money(undefined), "$0");
  assert.equal(money(0.0034), "$0.0034");
  assert.equal(money(0.293), "$0.293");
  assert.equal(money(12.3456), "$12.35");
});

test("a turn's cost in a line says where it went", () => {
  assert.equal(costText({}), "");
  assert.equal(costText({ total: 0.293, llm: 0.003, stt: 0.27, tts: 0.02, stt_s: 3600, tts_chars: 500 }),
    "$0.293 (model $0.0030 · speech in $0.270 · speech out $0.020) · 3600 s heard, 500 characters spoken");
  assert.equal(costText({ total: 0, llm: 0, unpriced_tokens: 1200 }), "$0 · 1200 tokens not priced");
});

test("ranges are whole months and years in local time", () => {
  const now = new Date(2026, 11, 22, 23, 30);
  const s = (d) => Math.floor(d.getTime() / 1000);
  assert.deepEqual(rangeFor("month", now), { since: s(new Date(2026, 11, 1)) });
  assert.deepEqual(rangeFor("last-month", now), { since: s(new Date(2026, 10, 1)), until: s(new Date(2026, 11, 1)) });
  assert.deepEqual(rangeFor("last-month", new Date(2027, 0, 5)), { since: s(new Date(2026, 11, 1)), until: s(new Date(2027, 0, 1)) });
  assert.deepEqual(rangeFor("year", now), { since: s(new Date(2026, 0, 1)) });
  assert.equal(rangeFor("30d", now).since, s(now) - 30 * 86400);
  assert.deepEqual(rangeFor("all", now), {});
});

test("names, months and bar shares", () => {
  assert.equal(personName(""), "Not recognised");
  assert.equal(personName("ryan"), "ryan");
  assert.equal(monthName("2026-12"), "December 2026");
  assert.equal(monthName("odd"), "odd");
  assert.deepEqual(shares([{ total: 2 }, { total: 1 }, { total: 0 }]), [100, 50, 0]);
  assert.deepEqual(shares([{ total: 0 }]), [0]);
});

test("Reports holds Conversations, Cost and Monthly; Settings holds Agents", () => {
  assert.deepEqual(sectionOf("conversations", "s-1"), { section: "reports", page: "conversations" });
  assert.deepEqual(sectionOf("reports", ""), { section: "reports", page: "cost" });
  assert.deepEqual(sectionOf("reports", "monthly"), { section: "reports", page: "monthly" });
  assert.deepEqual(sectionOf("agents", ""), { section: "settings", page: "agents" });
  assert.deepEqual(sectionOf("settings", ""), { section: "settings", page: "general" });
  assert.deepEqual(sectionOf("settings", "voice-access"), { section: "settings", page: "" });
  assert.deepEqual(sectionOf("devices", "x"), { section: "devices", page: "" });
  assert.deepEqual(sectionOf("", ""), { section: "talk", page: "" });
  assert.deepEqual(SECTIONS.reports.map(([k]) => k), ["conversations", "cost", "monthly"]);
});

test("the bar under the header lists the section's pages, the current one marked", () => {
  const made = [];
  const h = (tag, attrs, text) => { const el = { tag, attrs, text }; made.push(el); return el; };
  const el = { hidden: false, kids: null, replaceChildren(...k) { this.kids = k; } };
  renderSubnav(el, h, { section: "reports", page: "cost" });
  assert.equal(el.hidden, false);
  assert.deepEqual(el.kids.map((k) => [k.attrs.href, k.text, k.attrs.class]),
    [["#conversations", "Conversations", ""], ["#reports/cost", "Cost", "on"], ["#reports/monthly", "Monthly", ""]]);
  renderSubnav(el, h, { section: "talk", page: "" });
  assert.equal(el.hidden, true);
  assert.deepEqual(el.kids, []);
});
