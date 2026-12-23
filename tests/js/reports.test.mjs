// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import { test } from "node:test";
import assert from "node:assert/strict";
import { SECTIONS, estimateNote, money, monthText, oldRoute, rangeOf, rangeQuery, sectionOf, userText }
  from "../../src/homespeak/core/ui/reports.js";
import { CONV, turnCostText } from "../../src/homespeak/core/ui/conversations.js";

test("old routes lead to where the pages live now", () => {
  assert.equal(oldRoute("#agents"), "#settings/agents");
  assert.equal(oldRoute("#agents/rocky"), "#settings/agents");
  assert.equal(oldRoute("#conversations"), "#reports/conversations");
  assert.equal(oldRoute("#conversations/s-20261222-1"), "#reports/conversations/s-20261222-1");
  assert.equal(oldRoute("#conversations/timers"), "#reports/conversations/timers");
  assert.equal(oldRoute("#reports"), "#reports/conversations");
  assert.equal(oldRoute("#reports/cost"), null);
  assert.equal(oldRoute("#settings/agents"), null);
  assert.equal(oldRoute("#talk"), null);
  assert.equal(CONV, "#reports/conversations");
});

test("Reports and Settings have their pages in a row, the open one marked", () => {
  assert.deepEqual(SECTIONS.reports.map((p) => p.title), ["Conversations", "Cost", "Monthly summary"]);
  assert.deepEqual(SECTIONS.settings.map((p) => p.title), ["General", "Agents"]);
  assert.equal(sectionOf("reports", "cost"), "cost");
  assert.equal(sectionOf("reports", "conversations/s-1"), "conversations");
  assert.equal(sectionOf("reports", ""), "conversations");
  assert.equal(sectionOf("settings", "agents"), "agents");
  assert.equal(sectionOf("settings", "integrations/openrouter"), "general");
  assert.equal(sectionOf("talk", ""), "");
});

test("money shows a turn's fraction of a cent", () => {
  assert.equal(money(0), "$0");
  assert.equal(money(12.345), "$12.35");
  assert.equal(money(0.0423), "$0.042");
  assert.equal(money(0.00123), "$0.0012");
  assert.equal(money(0.00001), "<$0.0001");
  assert.equal(userText(""), "Not recognised");
  assert.equal(userText("ryan"), "ryan");
});

test("ranges, months and estimates", () => {
  const now = new Date(2026, 11, 22, 15, 0, 0);
  // the server works the dates out in the house's time zone (#141, Codex on #145)
  assert.deepEqual(rangeOf("month", now), { range: "month" });
  assert.deepEqual(rangeOf("last-month", now), { range: "last-month" });
  assert.deepEqual(rangeOf("all", now), {});
  assert.deepEqual(rangeOf("bogus", now), {});
  assert.equal(rangeQuery(rangeOf("7d"), { user: "ryan" }), "range=7d&user=ryan");
  assert.equal(rangeQuery({ since: 5 }, { user: "", sort: "cost" }), "since=5&user=&sort=cost");
  assert.equal(monthText("2026-12"), "December 2026");
  assert.equal(estimateNote({}), "");
  assert.match(estimateNote({ estimated_turns: 3, unpriced_turns: 1 }), /3 turns from before the meter .* 1 turn has a call with no price/);
});

test("a turn's cost line says its parts and what is estimated", () => {
  assert.equal(turnCostText({ usd: 0.0035, parts: { llm: 0.002, stt: 0.0015, keyterms: 0, tts: 0 }, estimated: ["stt"] }),
    "$0.0035 (model $0.0020, speech to text $0.0015) · estimated: stt");
  assert.equal(turnCostText({ usd: 0, parts: {}, unpriced: ["openrouter/gpt-realtime"] }), "$0 · no price for openrouter/gpt-realtime");
});

// ------------------------------------------------------------------ the pages, on a tiny stand-in DOM
class El {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {}; this.listeners = {}; this.className = ""; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(k, f) { this.listeners[k] = f; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  get text() { return this.children.map((c) => (typeof c === "string" ? c : c.text)).join(""); }
}
function setup() {
  const h = (tag, attrs = {}, ...kids) => {
    const el = new El(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k.startsWith("on")) el.addEventListener(k.slice(2), v); else if (k === "class") el.className = v; else el.setAttribute(k, v);
    }
    for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) el.append(c.tagName ? c : String(c));
    return el;
  };
  return { h, main: new El("main") };
}
const find = (el, pred, out = []) => { if (el && el.tagName) { if (pred(el)) out.push(el); for (const c of el.children) find(c, pred, out); } return out; };
const totals = (usd, o = {}) => ({ usd, turns: 3, sessions: 2, parts: { llm: usd / 2, stt: usd / 4, keyterms: 0, tts: usd / 4 },
  models: [{ model: "anthropic/claude-haiku-4.5", usd: usd / 2 }], estimated_turns: 0, unpriced_turns: 0, ...o });
const report = { ok: true, total: totals(1.5, { estimated_turns: 2 }), prices: "2026-12-22", timezone: "America/Los_Angeles", people: ["", "ryan"],
  users: [{ user: "ryan", ...totals(1.2) }, { user: "", ...totals(0.3) }],
  months: [{ month: "2026-12", ...totals(1.0), users: [{ user: "ryan", ...totals(1.0) }] }, { month: "2026-11", ...totals(0.5), users: [] }] };

test("the Cost page shows the total, per person and part, and the conversations by cost", async () => {
  const { mountCost } = await import("../../src/homespeak/core/ui/reports.js");
  const { h, main } = setup();
  const calls = [];
  const sessions = { ok: true, total: 1, limit: 50, offset: 0, next_offset: null,
    sessions: [{ id: "s-1", started_at: 1000, last_at: 1010, turns: 2, usd: 0.0123, device: "voice-left", room: "bedroom", users: ["ryan"], unattributed: true }] };
  const api = async (m, path) => { calls.push(path); return path.startsWith("api/reports/cost/sessions") ? sessions : report; };
  const nav = [];
  await mountCost({ h, api, toast: (x) => { throw new Error(x); }, main, navigate: (x) => nav.push(x) });
  assert.equal(calls[0], "api/reports/cost?range=month");           // this month by default, in the house's zone
  assert.equal(calls[1], "api/reports/cost/sessions?range=month&sort=recent&limit=50");
  const text = main.text;
  assert.match(text, /\$1\.50/);
  assert.match(text, /Not recognised/);
  assert.match(text, /Speech to text/);
  assert.match(text, /anthropic\/claude-haiku-4\.5/);
  assert.match(text, /2 turns from before the meter/);
  const row = find(main, (e) => e.tagName === "TR" && e.className === "conv-row")[0];
  assert.match(row.text, /ryan \+ not recognised/);
  assert.match(row.text, /\$0\.012/);
  row.listeners.click();
  assert.deepEqual(nav, ["#reports/conversations/s-1"]);
});

test("the Monthly summary shows each month with its people and models", async () => {
  const { mountMonthly } = await import("../../src/homespeak/core/ui/reports.js");
  const { h, main } = setup();
  const calls = [];
  await mountMonthly({ h, api: async (m, path) => { calls.push(path); return report; }, toast: (x) => { throw new Error(x); }, main });
  assert.deepEqual(calls, ["api/reports/cost"]);
  const text = main.text;
  assert.match(text, /December 2026/);
  assert.match(text, /November 2026/);
  assert.match(text, /America\/Los_Angeles/);
  assert.equal(find(main, (e) => e.tagName === "DETAILS").length, 2);
});
