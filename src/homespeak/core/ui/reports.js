// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Reports > Cost and Reports > Monthly (#141): what the voice exchanges cost, from the turn log. Model calls
// (the chain brain's model, a realtime brain, a web search) cost what OpenRouter billed; speech to text and text to
// speech are estimates from the listening time and the spoken characters at voice.yaml's `costs:` rates. The server
// side is voice/turnlog/costs.py, through core's /api/reports/costs.

export const RANGES = [
  ["month", "This month"], ["last-month", "Last month"], ["30d", "Last 30 days"], ["year", "This year"], ["all", "All time"],
];

// Dollars for a report: cents for most sums, more places under a cent so a single turn isn't "$0.00".
export function money(usd) {
  const v = Number(usd) || 0;
  if (v === 0) return "$0";
  if (Math.abs(v) < 0.01) return `$${v.toFixed(4)}`;
  if (Math.abs(v) < 1) return `$${v.toFixed(3)}`;
  return `$${v.toFixed(2)}`;
}

// A turn's or a conversation's cost in a line: "$0.012 (model $0.003 · speech in $0.008 · speech out $0.001)".
export function costText(cost) {
  if (!cost || typeof cost.total !== "number") return "";
  const parts = [["llm", "model"], ["stt", "speech in"], ["tts", "speech out"]]
    .filter(([k]) => cost[k]).map(([k, name]) => `${name} ${money(cost[k])}`);
  const extra = [];
  if (cost.stt_s) extra.push(`${cost.stt_s} s heard`);
  if (cost.tts_chars) extra.push(`${cost.tts_chars} characters spoken`);
  if (cost.unpriced_tokens) extra.push(`${cost.unpriced_tokens} tokens not priced`);
  return `${money(cost.total)}${parts.length ? ` (${parts.join(" · ")})` : ""}${extra.length ? ` · ${extra.join(", ")}` : ""}`;
}

// since/until (epoch seconds) of a range, in the browser's time (the house's, on the house's page).
export function rangeFor(key, now = new Date()) {
  const y = now.getFullYear(), m = now.getMonth();
  const s = (d) => Math.floor(d.getTime() / 1000);
  if (key === "month") return { since: s(new Date(y, m, 1)) };
  if (key === "last-month") return { since: s(new Date(y, m - 1, 1)), until: s(new Date(y, m, 1)) };
  if (key === "30d") return { since: s(now) - 30 * 86400 };
  if (key === "year") return { since: s(new Date(y, 0, 1)) };
  return {};
}

export const personName = (p) => p || "Not recognised";

// "2026-12" as "December 2026".
export function monthName(ym) {
  const [y, m] = String(ym).split("-").map(Number);
  if (!y || !m) return String(ym);
  return new Date(y, m - 1, 1).toLocaleString("en-US", { month: "long", year: "numeric" });
}

// Each row's share of the largest, for the bars (0..100).
export function shares(rows, key = "total") {
  const max = Math.max(0, ...rows.map((r) => Number(r[key]) || 0));
  return rows.map((r) => (max > 0 ? Math.round(((Number(r[key]) || 0) / max) * 100) : 0));
}

const RANGE_KEY = "homespeak.reports.range";
const NOTE = "Model calls are what OpenRouter billed. Speech to text and text to speech are estimates: the time listened and the characters spoken, at the rates in voice.yaml (costs:). Months and days are in the house's time zone.";

export async function mountReports({ h, api, toast, main, sub = "cost" }) {
  let alive = true;
  const page = sub === "monthly" ? "monthly" : "cost";
  const when = (t) => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  const bar = (pct) => h("span", { class: "rep-bar", style: `width:${pct}%` });
  const table = (head, rows) => h("div", { class: "table-scroll" }, h("table", { class: "rep-table" },
    h("thead", {}, h("tr", {}, head.map((x) => h("th", {}, x)))), h("tbody", {}, rows)));
  const kinds = (r) => [h("td", { class: "num" }, money(r.llm)), h("td", { class: "num" }, money(r.stt)), h("td", { class: "num" }, money(r.tts))];

  async function draw() {
    const range = page === "monthly" ? "all" : (localStorage.getItem(RANGE_KEY) || "month");
    const q = new URLSearchParams(Object.entries(rangeFor(range)).map(([k, v]) => [k, String(v)]));
    const d = await api("GET", "api/reports/costs" + (q.toString() ? "?" + q : ""));
    if (!alive) return;
    const t = d.total || {};
    const head = h("div", { class: "conv-head" }, h("h2", {}, page === "monthly" ? "Cost by month" : "Cost"),
      h("button", { type: "button", onclick: () => draw().catch((x) => toast(x.message, true)) }, "Refresh"));
    if (page === "cost") {
      head.append(h("select", { "aria-label": "Range", onchange: (e) => { localStorage.setItem(RANGE_KEY, e.target.value); draw().catch((x) => toast(x.message, true)); } },
        RANGES.map(([k, text]) => h("option", { value: k, selected: k === range }, text))));
    }
    const tiles = h("div", { class: "rep-tiles" },
      [["Total", money(t.total)], ["Model calls", money(t.llm)], ["Speech in", money(t.stt)], ["Speech out", money(t.tts)],
        ["Conversations", String(t.sessions || 0)], ["Turns", String(t.turns || 0)]]
        .map(([k, v]) => h("div", { class: "rep-tile" }, h("small", {}, k), h("b", {}, v))));
    const notes = [h("p", { class: "hint" }, NOTE)];
    if (d.unpriced_tokens) notes.push(h("p", { class: "hint" }, `${d.unpriced_tokens} tokens came back without a price (a realtime brain) and aren't counted.`));
    let body;
    if (page === "monthly") {
      const months = d.months || [];
      const pct = shares(months);
      body = [months.length ? table(["Month", "Total", "", "Model", "Speech in", "Speech out", "Conversations", "Turns", "By person", "By model"],
        months.map((m, i) => h("tr", {}, h("td", {}, monthName(m.month)), h("td", { class: "num" }, h("b", {}, money(m.total))),
          h("td", { class: "rep-bar-cell" }, bar(pct[i])), ...kinds(m), h("td", { class: "num" }, String(m.sessions)), h("td", { class: "num" }, String(m.turns)),
          h("td", {}, (m.people || []).map((p) => h("div", {}, `${personName(p.name)} ${money(p.total)}`))),
          h("td", {}, (m.models || []).slice(0, 4).map((p) => h("div", { class: "muted" }, `${p.name} ${money(p.total)}`))))))
        : h("p", { class: "muted" }, "Nothing in the turn log yet.")];
    } else {
      const people = d.people || [], models = d.models || [], devices = d.devices || [], days = d.days || [];
      const pp = shares(people), mp = shares(models), dp = shares(devices), yp = shares(days);
      body = [
        h("h3", {}, "By person"),
        people.length ? table(["Person", "Total", "", "Model", "Speech in", "Speech out", "Conversations", "Turns"],
          people.map((p, i) => h("tr", {}, h("td", {}, personName(p.person)), h("td", { class: "num" }, h("b", {}, money(p.total))),
            h("td", { class: "rep-bar-cell" }, bar(pp[i])), ...kinds(p), h("td", { class: "num" }, String(p.sessions)), h("td", { class: "num" }, String(p.turns)))))
          : h("p", { class: "muted" }, "Nothing in this range."),
        h("h3", {}, "By model or provider"),
        table(["Model", "Total", ""], models.map((m, i) => h("tr", {}, h("td", {}, h("code", {}, m.name)), h("td", { class: "num" }, money(m.total)), h("td", { class: "rep-bar-cell" }, bar(mp[i]))))),
        h("h3", {}, "By device"),
        table(["Device", "Total", "", "Conversations", "Turns"], devices.map((x, i) => h("tr", {}, h("td", {}, x.device || "—"), h("td", { class: "num" }, money(x.total)),
          h("td", { class: "rep-bar-cell" }, bar(dp[i])), h("td", { class: "num" }, String(x.sessions)), h("td", { class: "num" }, String(x.turns))))),
        h("h3", {}, "By day"),
        table(["Day", "Total", "", "Turns"], days.slice().reverse().map((x, i) => h("tr", {}, h("td", {}, x.day), h("td", { class: "num" }, money(x.total)),
          h("td", { class: "rep-bar-cell" }, bar(yp[days.length - 1 - i])), h("td", { class: "num" }, String(x.turns))))),
        h("h3", {}, "Costliest conversations"),
        table(["Started", "Device", "People", "Turns", "Cost"], (d.sessions || []).map((s) => h("tr", {},
          h("td", {}, h("a", { href: "#conversations/" + encodeURIComponent(s.id) }, when(s.started_at))), h("td", {}, s.device),
          h("td", {}, (s.people || []).join(", ") || h("span", { class: "muted" }, "—")), h("td", { class: "num" }, String(s.turns)),
          h("td", { class: "num" }, money(s.total))))),
      ];
    }
    main.replaceChildren(h("section", { class: "panel conv rep" }, head, tiles, ...notes, ...body));
  }

  await draw();
  return () => { alive = false; };
}
