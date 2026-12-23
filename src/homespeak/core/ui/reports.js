// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Reports (#141): Conversations (conversations.js), Cost (what the turns cost: in all, per person, per part and
// model, per conversation) and Monthly summary (each month, per person and per model). Settings has its own pages
// the same way (General, Agents). The numbers come from voice/turnlog/cost.py through core's /api/reports/cost:
// the model's cost is what OpenRouter charged; speech to text and text to speech are priced from what each turn
// metered and a price list, so they are estimates, and turns from before the meter are estimated from their text.

// The pages of a section, in the order the row under the bar shows them.
export const SECTIONS = {
  reports: [
    { id: "conversations", title: "Conversations", hash: "#reports/conversations" },
    { id: "cost", title: "Cost", hash: "#reports/cost" },
    { id: "monthly", title: "Monthly summary", hash: "#reports/monthly" },
  ],
  settings: [
    { id: "general", title: "General", hash: "#settings" },
    { id: "agents", title: "Agents", hash: "#settings/agents" },
  ],
};

// Which page of a section a route is on (its first part; Settings' other pages are General's).
export function sectionOf(tab, sub = "") {
  const first = (sub || "").split("/")[0];
  const pages = SECTIONS[tab] || [];
  if (pages.some((p) => p.id === first)) return first;
  return pages[0]?.id || "";
}

// Where an old route lives now (null: it hasn't moved). #agents was a tab of its own and #conversations too.
export function oldRoute(hash = "") {
  const h = hash || "";
  if (h === "#agents" || h.startsWith("#agents/")) return "#settings/agents";
  if (h === "#conversations") return "#reports/conversations";
  if (h.startsWith("#conversations/")) return "#reports/conversations/" + h.slice("#conversations/".length);
  if (h === "#reports" || h === "#reports/") return "#reports/conversations";
  return null;
}

// Dollars, with enough places that a turn's fraction of a cent shows.
export function money(usd) {
  const v = Number(usd) || 0;
  if (v === 0) return "$0";
  const a = Math.abs(v);
  const places = a >= 1 ? 2 : a >= 0.01 ? 3 : 4;
  const s = a < 0.0001 ? "<$0.0001" : `$${a.toFixed(places)}`;
  return v < 0 ? `-${s}` : s;
}

export const PART_TEXT = { llm: "Model (OpenRouter)", stt: "Speech to text", keyterms: "Keyterm premium", tts: "Text to speech" };

export const userText = (u) => (u ? u : "Not recognised");

// The range a preset means, in the browser's time: {since, until} epoch seconds (either may be missing).
export function rangeOf(preset, now = new Date()) {
  const y = now.getFullYear(), m = now.getMonth();
  const s = (d) => Math.floor(d.getTime() / 1000);
  switch (preset) {
    case "month": return { since: s(new Date(y, m, 1)) };
    case "last-month": return { since: s(new Date(y, m - 1, 1)), until: s(new Date(y, m, 1)) };
    case "7d": return { since: s(now) - 7 * 86400 };
    case "30d": return { since: s(now) - 30 * 86400 };
    case "year": return { since: s(new Date(y, 0, 1)) };
    default: return {};
  }
}
export const PRESETS = [["month", "This month"], ["last-month", "Last month"], ["7d", "Last 7 days"],
  ["30d", "Last 30 days"], ["year", "This year"], ["all", "All time"]];

export function rangeQuery(range = {}, extra = {}) {
  const p = new URLSearchParams();
  if (range.since != null) p.set("since", String(range.since));
  if (range.until != null) p.set("until", String(range.until));
  for (const [k, v] of Object.entries(extra)) if (v !== undefined && v !== null) p.set(k, String(v));
  return p.toString();
}

// "2026-12" -> "December 2026"
export function monthText(m) {
  const [y, mo] = String(m || "").split("-").map(Number);
  if (!y || !mo) return String(m || "");
  return new Date(y, mo - 1, 1).toLocaleString("en-US", { month: "long", year: "numeric" });
}

// What is estimated in a total, in a sentence; "" when nothing is.
export function estimateNote(t = {}) {
  const parts = [];
  if (t.estimated_turns) parts.push(`${t.estimated_turns} turn${t.estimated_turns === 1 ? "" : "s"} from before the meter (Dec 22 2026) are estimated from their text`);
  if (t.unpriced_turns) parts.push(`${t.unpriced_turns} turn${t.unpriced_turns === 1 ? " has" : "s have"} a call with no price (left out)`);
  return parts.length ? parts.join("; ") + "." : "";
}

const when = (t) => (t ? new Date(t * 1000).toLocaleString() : "");
const state = { preset: "month", user: null, sort: "recent", offset: 0 };

// A table's head; the columns named in `nums` hold numbers and line up on the right.
const NUMS = new Set(["Cost", "Total", "Conversations", "Turns", "Model (OpenRouter)", "Speech to text", "Keyterm premium", "Text to speech"]);
function head(h, cols) {
  return h("thead", {}, h("tr", {}, cols.map((x) => h("th", { class: NUMS.has(x) ? "num" : null }, x))));
}

function bar(h, share) {
  const pct = Math.max(0, Math.min(100, Math.round((share || 0) * 100)));
  return h("span", { class: "cost-bar", "aria-hidden": "true" }, h("span", { style: `width:${pct}%` }));
}

function totalsCards(h, t) {
  const per = t.sessions ? t.usd / t.sessions : 0;
  const card = (label, value) => h("div", { class: "cost-card" }, h("div", { class: "hint" }, label), h("strong", {}, value));
  return h("div", { class: "cost-cards" }, card("Total", money(t.usd)), card("Conversations", String(t.sessions || 0)),
    card("Turns", String(t.turns || 0)), card("Per conversation", money(per)));
}

function partsTable(h, t) {
  const total = t.usd || 0;
  return h("table", { class: "cost-table" },
    head(h, ["What", "Cost", ""]),
    h("tbody", {}, Object.entries(t.parts || {}).map(([k, v]) => h("tr", {},
      h("td", {}, PART_TEXT[k] || k), h("td", { class: "num" }, money(v)), h("td", {}, bar(h, total ? v / total : 0))))));
}

function modelsTable(h, t) {
  const total = t.usd || 0;
  if (!(t.models || []).length) return h("p", { class: "muted" }, "Nothing priced in this range.");
  return h("table", { class: "cost-table" },
    head(h, ["Model or provider", "Cost", ""]),
    h("tbody", {}, t.models.map((m) => h("tr", {},
      h("td", {}, h("code", {}, m.model)), h("td", { class: "num" }, money(m.usd)), h("td", {}, bar(h, total ? m.usd / total : 0))))));
}

function usersTable(h, users, total, pick) {
  if (!users.length) return h("p", { class: "muted" }, "No turns in this range.");
  return h("table", { class: "cost-table" },
    head(h, ["Person", "Cost", "Conversations", "Turns", ""]),
    h("tbody", {}, users.map((u) => h("tr", {},
      h("td", {}, pick ? h("a", { href: "#reports/cost", onclick: (e) => { e.preventDefault(); pick(u.user); } }, userText(u.user)) : userText(u.user)),
      h("td", { class: "num" }, money(u.usd)), h("td", { class: "num" }, String(u.sessions)), h("td", { class: "num" }, String(u.turns)),
      h("td", {}, bar(h, total ? u.usd / total : 0))))));
}

// ------------------------------------------------------------------ Cost
export async function mountCost({ h, api, toast, main, navigate }) {
  let alive = true;
  const fail = (x) => toast(x.message, true);

  async function draw() {
    const range = rangeOf(state.preset);
    const userQ = state.user === null ? {} : { user: state.user };
    const [d, s] = await Promise.all([
      api("GET", "api/reports/cost?" + rangeQuery(range, userQ)),
      api("GET", "api/reports/cost/sessions?" + rangeQuery(range, { ...userQ, sort: state.sort, offset: state.offset || undefined, limit: 50 })),
    ]);
    if (!alive) return;
    const t = d.total || {};
    const opt = (v, text, cur) => h("option", { value: v, selected: v === cur }, text);
    const preset = h("select", { id: "cost-range", onchange: (e) => { state.preset = e.target.value; state.offset = 0; draw().catch(fail); } },
      PRESETS.map(([v, text]) => opt(v, text, state.preset)));
    const people = h("select", { id: "cost-user", onchange: (e) => { state.user = e.target.value === "*" ? null : e.target.value; state.offset = 0; draw().catch(fail); } },
      opt("*", "Everyone", state.user === null ? "*" : state.user), (d.people || []).map((u) => opt(u, userText(u), state.user)));
    const sort = h("select", { id: "cost-sort", onchange: (e) => { state.sort = e.target.value; state.offset = 0; draw().catch(fail); } },
      opt("recent", "Latest first", state.sort), opt("cost", "Most expensive first", state.sort));
    const pick = (u) => { state.user = u; state.offset = 0; draw().catch(fail); };
    const field = (id, text, el) => h("div", {}, h("label", { for: id }, text), el);
    const rows = (s.sessions || []).map((c) => {
      const go = () => navigate("#reports/conversations/" + encodeURIComponent(c.id));
      return h("tr", { class: "conv-row", tabindex: 0, onclick: go, onkeydown: (e) => { if (e.key === "Enter") go(); } },
        h("td", {}, when(c.started_at)), h("td", {}, c.device, c.room ? h("small", { class: "muted" }, ` ${c.room}`) : null),
        h("td", {}, c.users.length ? c.users.map(userText).join(", ") : userText(""), c.users.length && c.unattributed ? h("small", { class: "muted" }, " + not recognised") : null),
        h("td", { class: "num" }, String(c.turns)), h("td", { class: "num" }, money(c.usd)));
    });
    const end = (state.offset || 0) + (s.sessions || []).length;
    const pager = h("div", { class: "actions" },
      h("span", { class: "muted" }, s.total ? `${(state.offset || 0) + 1}–${end} of ${s.total}` : "No conversations in this range."),
      h("button", { type: "button", disabled: !state.offset, onclick: () => { state.offset = Math.max(0, state.offset - (s.limit || 50)); draw().catch(fail); } }, "Newer"),
      h("button", { type: "button", disabled: s.next_offset == null, onclick: () => { state.offset = s.next_offset; draw().catch(fail); } }, "Older"));
    const note = estimateNote(t);
    main.replaceChildren(
      h("section", { class: "panel" },
        h("div", { class: "conv-head" }, h("h2", {}, "Cost"), h("button", { type: "button", onclick: () => draw().catch(fail) }, "Refresh")),
        h("form", { class: "conv-filters", onsubmit: (e) => e.preventDefault() },
          field("cost-range", "When", preset), field("cost-user", "Person", people)),
        totalsCards(h, t),
        h("p", { class: "hint" }, "Model calls are what OpenRouter charged. Speech to text, its keyterm premium and text to speech are estimates from the seconds and characters each turn sent and ElevenLabs' and Fish Audio's list prices (", d.prices || "", "), not the bill.",
          note ? " " + note : "")),
      h("div", { class: "cost-grid" },
        h("section", { class: "panel" }, h("h3", {}, "By person"), usersTable(h, d.users || [], t.usd, state.user === null ? pick : null)),
        h("section", { class: "panel" }, h("h3", {}, "By part"), partsTable(h, t), h("h3", {}, "By model or provider"), modelsTable(h, t))),
      h("section", { class: "panel" },
        h("div", { class: "conv-head" }, h("h3", {}, "Conversations"), field("cost-sort", "Order", sort)),
        h("div", { class: "table-scroll" }, h("table", { class: "conv-table cost-table" },
          head(h, ["Started", "Device", "Person", "Turns", "Cost"]),
          h("tbody", {}, rows))),
        pager));
  }

  await draw();
  return () => { alive = false; };
}

// ------------------------------------------------------------------ Monthly summary
export async function mountMonthly({ h, api, toast, main }) {
  let alive = true;
  const fail = (x) => toast(x.message, true);

  async function draw() {
    const d = await api("GET", "api/reports/cost");
    if (!alive) return;
    const months = d.months || [];
    const cols = ["Month", "Total", ...Object.values(PART_TEXT), "Conversations", "Turns"];
    const rows = months.map((m) => h("tr", {},
      h("td", {}, monthText(m.month)), h("td", { class: "num" }, h("strong", {}, money(m.usd))),
      ...Object.keys(PART_TEXT).map((k) => h("td", { class: "num" }, money(m.parts?.[k] || 0))),
      h("td", { class: "num" }, String(m.sessions)), h("td", { class: "num" }, String(m.turns))));
    const details = months.map((m) => h("details", { class: "panel", open: m === months[0] },
      h("summary", {}, h("strong", {}, monthText(m.month)), h("span", { class: "hint" }, ` · ${money(m.usd)}`)),
      h("div", { class: "cost-grid" },
        h("div", {}, h("h3", {}, "By person"), usersTable(h, m.users || [], m.usd, null)),
        h("div", {}, h("h3", {}, "By model or provider"), modelsTable(h, m))),
      estimateNote(m) ? h("p", { class: "hint" }, estimateNote(m)) : null));
    main.replaceChildren(
      h("section", { class: "panel" },
        h("div", { class: "conv-head" }, h("h2", {}, "Monthly summary"), h("button", { type: "button", onclick: () => draw().catch(fail) }, "Refresh")),
        h("p", { class: "hint" }, `Months in the house's time zone (${d.timezone || "UTC"}). All time: ${money(d.total?.usd)} over ${d.total?.sessions || 0} conversations. Speech is estimated (see Cost).`),
        months.length ? h("div", { class: "table-scroll" }, h("table", { class: "cost-table" },
          head(h, cols), h("tbody", {}, rows)))
          : h("p", { class: "muted" }, "No turns yet.")),
      ...details);
  }

  await draw();
  return () => { alive = false; };
}
