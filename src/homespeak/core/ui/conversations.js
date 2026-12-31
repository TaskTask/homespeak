// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Conversations: the turn log as conversations, for finding what went wrong with voice. The list shows each
// conversation (a device's or a web chat's turns within its follow-up window) with its device, room, time, turn
// count and what failed in it, with filters; a conversation shows its turns in order as a chat: the wake and its
// check, who was talking, the partial and final transcript, every tool call with its arguments and result, the
// reply, the model's responses and usage, latencies, errors and why it ended, and the audio both ways. Turns that
// didn't simply work are marked. The server side is voice/turnlog/api.py, through core's /api/conversations.

import { money } from "./reports.js";

// The page's place: Reports > Conversations (#141; #conversations/... still leads here, reports.js oldRoute).
export const CONV = "#reports/conversations";

// turns.keep_text_days and keep_audio_days, as the voice engine says them (item 275).
export function retentionText(r) {
  if (!r || r.audio_days == null) return "";
  const days = (n) => `${n} day${n === 1 ? "" : "s"}`;
  const text = r.text_days ? `Text is kept ${days(r.text_days)}` : "Text is kept for good";
  return ` ${text}, audio ${days(r.audio_days)}${r.promoted_kept ? "; a turn promoted to an eval case keeps both" : ""}.`;
}

// Statuses that are fine; every other one is something to look at.
export const OK_STATUSES = new Set(["ok", "announce"]);
const STATUS_TEXT = {
  ok: "ok", announce: "announcement", in_progress: "in progress", interrupted: "interrupted", error: "error",
  no_reply: "no reply", no_speech: "nothing heard", false_wake: "false wake", ended: "cut short", cancelled: "cancelled",
};
const BAD = new Set(["error", "no_reply", "interrupted", "ended"]);
export const statusText = (s) => STATUS_TEXT[s] || s || "?";
export const statusLevel = (s) => (OK_STATUSES.has(s) ? "ok" : BAD.has(s) ? "bad" : "warn");
const STUCK_S = 300;      // a turn "in progress" this long after its last write has most likely died

const LATENCIES = [
  ["listen_to_end_of_speech", "speech"], ["stt_final", "STT final"], ["llm_first", "LLM first"],
  ["end_of_speech_to_action", "to action"], ["end_of_speech_to_text", "to text"],
  ["end_of_speech_to_audio", "to audio"], ["end_of_speech_to_done", "to done"],
];

// The issue a "report a bug" turn filed (#160, voice/bugreport/): {number, url, duplicate, reported, session}, or
// null. "report a bug" drafts it (report_bug) and "yes" posts it (file_bug, D145); a draft already filed answers with
// its number. The link is shown only when it is an https address on github.com.
export function bugReport(t) {
  const c = (t.tool_calls || []).find((x) => (x.name === "report_bug" || x.name === "file_bug") && x.result && x.result.number);
  if (!c) return null;
  const r = c.result;
  let url = "";
  try { const u = new URL(String(r.url || "")); if (u.protocol === "https:" && u.hostname === "github.com") url = u.href; } catch { /* no link */ }
  return { number: r.number, url, duplicate: !!r.duplicate, reported: r.reported_turn || "", session: r.reported_session || "" };
}

// "speech 1200 ms · STT final 180 ms · ..." in the order a turn goes.
export function latencyText(lat) {
  const l = lat || {};
  return LATENCIES.filter(([k]) => typeof l[k] === "number").map(([k, name]) => `${name} ${Math.round(l[k])} ms`).join(" · ");
}

// The model's token use over a turn's responses: each numeric field summed (prompt_tokens, completion_tokens...).
export function usageTotals(llm) {
  const out = {};
  for (const r of llm || []) {
    for (const [k, v] of Object.entries(r?.usage || {})) if (typeof v === "number") out[k] = (out[k] || 0) + v;
  }
  return out;
}

export function usageText(llm) {
  const u = usageTotals(llm);
  const keys = Object.keys(u);
  if (!keys.length) return "";
  return keys.map((k) => `${k.replace(/_tokens$/, "").replace(/_/g, " ")} ${Number.isInteger(u[k]) ? u[k] : u[k].toFixed(4)}`).join(" · ");
}

// A conversation's or turn's dollars (reports.js money), and a turn's cost by part with what is estimated.
export const costText = (usd) => (typeof usd === "number" ? money(usd) : "");
export function turnCostText(c = {}) {
  const names = { llm: "model", stt: "speech to text", keyterms: "keyterms", tts: "speech" };
  const parts = Object.entries(c.parts || {}).filter(([, v]) => v > 0).map(([k, v]) => `${names[k] || k} ${money(v)}`);
  const notes = [];
  if ((c.estimated || []).length) notes.push(`estimated: ${c.estimated.join(", ")}`);
  if ((c.unpriced || []).length) notes.push(`no price for ${c.unpriced.join(", ")}`);
  return [money(c.usd || 0) + (parts.length ? ` (${parts.join(", ")})` : ""), ...notes].join(" · ");
}

const num = (v, d = 2) => (typeof v === "number" ? v.toFixed(d) : "");

// How the turn began: the wake word and its score, the wake check's verdict, a tap, a follow-up, the web page.
export function wakeText(w = {}, brain = "") {
  const parts = [];
  if (w.announce) parts.push(w.alert ? "timer announcement" : w.morning_brief ? "morning brief" : "announcement");
  else if (w.web) parts.push(`web chat (${w.mic ? (w.stream ? "mic, streamed" : "mic") : "typed"})${w.agent ? `, agent ${w.agent}` : ""}`);
  else if (w.fallback) parts.push("fallback brain retry");
  else if (w.alert) parts.push("while a timer rang");
  else if (w.tap) parts.push("tap to talk");
  else if (w.exchange > 0) parts.push(`follow-up #${w.exchange}`);
  else if (w.word || w.score !== undefined) parts.push(`wake ${w.word || ""} ${num(w.score)}`.replace(/\s+/g, " ").trim());
  const v = w.verify;
  if (v) {
    const why = [v.reason, typeof v.pre_ms === "number" ? `${v.pre_ms} ms` : ""].filter(Boolean).join(" ");
    const verdict = v.passed === true ? "passed" : v.passed === false ? "REJECTED" : `no verdict${why ? ` (${why})` : ""}`;
    // the spotter's best score next to the verdict's threshold (D152), so a near miss shows
    const score = typeof v.score !== "number" ? ""
      : typeof v.threshold === "number" ? ` ${num(v.score, 3)} (needs ${num(v.threshold, 3)})` : ` ${num(v.score)}`;
    parts.push(`wake check ${verdict}${score}${v.mode ? ` [${v.mode}]` : ""}`);
  }
  if (w.missed_cue) parts.push("missed cue played");
  if (brain && brain !== "announce") parts.push(brain);
  return parts.join(" · ");
}

// Who was talking: the voice's match and score, or the sign-in on the web page.
export function speakerText(sp) {
  if (!sp || !Object.keys(sp).length) return "";
  let voice = "";
  if (sp.person) voice = `${sp.person} ${num(sp.score)}`;
  else if (sp.reason) voice = `not sure (${[sp.best, num(sp.score), sp.reason].filter(Boolean).join(" ")})`;
  if (sp.signed_in) {
    const head = sp.via === "conflict" ? `nobody: signed in ${sp.signed_in}, voice disagrees` : `${sp.as || "nobody"} (${sp.via || "sign-in"})`;
    return voice ? `${head}; voice ${voice}` : head;
  }
  return voice;
}

// What is odd about a turn, worst first: [{text, level}] with level "bad" or "warn".
export function turnProblems(t, now = Date.now() / 1000) {
  const out = [];
  const st = t.status || "";
  const heard = (t.heard || "").trim(), reply = (t.reply || "").trim();
  if (st === "in_progress") {
    const age = now - (t.updated_at || t.started_at || now);
    out.push(age > STUCK_S ? { text: `stuck in progress (${Math.round(age / 60)} min without a write)`, level: "bad" }
                           : { text: "in progress", level: "warn" });
  }
  if (st === "interrupted") out.push({ text: `interrupted: ${t.ended || "the server stopped"}`, level: "bad" });
  if (t.error && t.error !== "no speech" && t.error !== "cancelled") out.push({ text: `error: ${t.error}`, level: "bad" });
  if (st === "ended") out.push({ text: `cut short: ${t.ended}`, level: "bad" });
  if (st === "cancelled") out.push({ text: `cancelled${t.ended ? `: ${t.ended}` : ""}`, level: "warn" });
  if (st === "no_reply") out.push({ text: "heard words, no reply and no action", level: "bad" });
  if (st === "no_speech" && !t.wake?.announce) out.push({ text: "woke, but nothing was heard", level: "warn" });
  if (st === "false_wake") out.push({ text: "false wake: the wake check rejected it", level: "warn" });
  else if (t.wake?.verify?.passed === false) out.push({ text: "the wake check failed this wake (log mode)", level: "warn" });
  if (!heard && (t.partials || []).some((p) => (p || "").trim())) out.push({ text: "only a partial transcript, no final", level: "warn" });
  if (heard && !reply && (t.tool_calls || []).length && st === "ok") out.push({ text: "acted, but said nothing", level: "warn" });
  for (const c of t.tool_calls || []) {
    if (!("result" in c)) out.push({ text: `tool ${c.name} never returned`, level: "bad" });
    else if (c.result && typeof c.result === "object" && c.result.error) out.push({ text: `tool ${c.name}: ${String(c.result.error).slice(0, 120)}`, level: "warn" });
  }
  if (t.wake?.missed_cue) out.push({ text: "the missed cue played", level: "warn" });
  return out.sort((a, b) => (a.level === b.level ? 0 : a.level === "bad" ? -1 : 1));
}

export const turnLevel = (t, now) => {
  const p = turnProblems(t, now);
  return p.some((x) => x.level === "bad") ? "bad" : p.length ? "warn" : "ok";
};

// The query string for the list's filters ({device, room, status, q, from, to} with from/to as datetime-local
// strings), and paging.
export function filterQuery(f = {}, offset = 0, limit = 30) {
  const p = new URLSearchParams();
  for (const k of ["device", "room", "status", "q", "session"]) if (f[k]) p.set(k, String(f[k]).trim());
  for (const [k, name] of [["from", "since"], ["to", "until"]]) {
    if (!f[k]) continue;
    const t = new Date(f[k]).getTime();
    if (!Number.isNaN(t)) p.set(name, String(Math.floor(t / 1000)));
  }
  if (f.source) p.set("source", f.source);
  if (offset) p.set("offset", String(offset));
  if (limit) p.set("limit", String(limit));
  return p.toString();
}

// A conversation's turns and the timer events around it, in time order: [{type: "turn"|"timer", at, item}].
export function timeline(turns = [], timers = []) {
  const items = [...turns.map((t) => ({ type: "turn", at: t.started_at, item: t })),
                 ...timers.map((e) => ({ type: "timer", at: e.at, item: e }))];
  return items.sort((a, b) => a.at - b.at || (a.type === b.type ? 0 : a.type === "turn" ? -1 : 1));
}

const TIMER_EVENT = { created: "set", rang: "rang", stopped: "stopped", cancelled: "cancelled", snoozed: "snoozed",
  extended: "extended", expired: "rang out unanswered", edited: "changed", deleted: "deleted", spoken: "spoken",
  dropped: "dropped (too late to say)" };
export function timerText(e) {
  const what = e.kind === "reminder" ? `reminder "${e.name}"` : e.name || e.kind;
  const d = e.detail || {};
  const more = e.event === "extended" && d.added_s ? ` by ${Math.round(d.added_s)} s`
    : e.event === "created" && d.clock ? ` for ${d.clock}` : "";
  return `${what} ${TIMER_EVENT[e.event] || e.event}${more}`;
}

const when = (t) => (t ? new Date(t * 1000).toLocaleString() : "");
const clock = (t) => (t ? new Date(t * 1000).toLocaleTimeString() : "");
const json = (v) => { try { return JSON.stringify(v, null, 2); } catch { return String(v); } };

// ------------------------------------------------------------------ the page
const list = { filters: { status: "" }, offset: 0 };
const opened = new Set();          // <details> left open, kept across a refresh
const LIVE_KEY = "hs.conv.live";

export async function mountConversations({ h, api, toast, main, navigate, sub = "" }) {
  let timer = null, alive = true;
  const live = () => localStorage.getItem(LIVE_KEY) === "1";
  const busy = () => [...main.querySelectorAll("audio")].some((a) => !a.paused) || main.contains(document.activeElement)
    && ["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName);
  const sid = sub ? decodeURIComponent(sub) : "";
  // function declarations below are hoisted: the timer history, one conversation, or the list
  const draw = sid === "timers" ? () => drawTimers() : sid ? () => drawConversation(sid) : () => drawList();
  const schedule = () => {
    clearTimeout(timer);
    if (alive && live()) timer = setTimeout(async () => { if (!busy()) await draw().catch(() => {}); schedule(); }, 5000);
  };
  const liveBox = () => h("label", { class: "check conv-live" }, h("input", { type: "checkbox", checked: live(), onchange: (e) => {
    localStorage.setItem(LIVE_KEY, e.target.checked ? "1" : "0"); schedule(); } }), "Live");
  const tag = (text, level) => h("span", { class: `tag conv-${level}` }, text);
  const det = (key, summary, ...body) => h("details", { open: opened.has(key), ontoggle: (e) => {
    if (e.target.open) opened.add(key); else opened.delete(key); } }, h("summary", {}, summary), ...body);

  // ---------------------------------------------------------------- the list
  async function drawList() {
    const d = await api("GET", "api/conversations?" + filterQuery(list.filters, list.offset));
    if (!alive) return;
    const f = list.filters;
    const opt = (v, text, cur) => h("option", { value: v, selected: v === (cur || "") }, text);
    const device = h("select", { id: "conv-device" }, opt("", "All devices", f.device), (d.devices || []).map((x) => opt(x, x, f.device)));
    const room = h("select", { id: "conv-room" }, opt("", "All rooms", f.room), (d.rooms || []).map((x) => opt(x, x, f.room)));
    const status = h("select", { id: "conv-status" }, opt("", "Any outcome", f.status), opt("problems", "Problems only", f.status),
      (d.statuses || []).map((s) => opt(s, statusText(s), f.status)));
    const q = h("input", { id: "conv-q", type: "search", placeholder: "Words heard or said, a tool, an error", value: f.q || "" });
    const from = h("input", { id: "conv-from", type: "datetime-local", value: f.from || "" });
    const to = h("input", { id: "conv-to", type: "datetime-local", value: f.to || "" });
    const apply = (e) => {
      e?.preventDefault();
      list.filters = { device: device.value, room: room.value, status: status.value, q: q.value.trim(), from: from.value, to: to.value };
      list.offset = 0;
      drawList().catch((x) => toast(x.message, true));
    };
    const field = (id, text, el) => h("div", {}, h("label", { for: id }, text), el);
    const form = h("form", { class: "conv-filters", onsubmit: apply },
      field("conv-device", "Device", device), field("conv-room", "Room", room), field("conv-status", "Outcome", status),
      field("conv-q", "Search", q), field("conv-from", "From", from), field("conv-to", "To", to),
      h("div", { class: "actions" }, h("button", { class: "primary" }, "Apply"),
        h("button", { type: "button", onclick: () => { list.filters = { status: "" }; list.offset = 0; drawList().catch((x) => toast(x.message, true)); } }, "Reset")));
    const rows = (d.sessions || []).map((s) => {
      const level = s.problems ? (Object.keys(s.statuses || {}).some((k) => BAD.has(k)) ? "bad" : "warn") : "ok";
      const go = () => navigate(CONV + "/" + encodeURIComponent(s.id));
      return h("tr", { class: `conv-row conv-${level}`, tabindex: 0, onclick: go, onkeydown: (e) => { if (e.key === "Enter") go(); } },
        h("td", {}, h("span", { class: `dot ${level === "ok" ? "ok" : level}` }), when(s.started_at)),
        h("td", {}, s.device, s.web_user ? h("small", { class: "muted" }, ` ${s.web_user}`) : null),
        h("td", {}, s.room || h("span", { class: "muted" }, "—")),
        h("td", {}, String(s.turns)),
        h("td", { class: "num" }, costText(s.usd)),
        h("td", { class: "conv-words" }, s.first_heard || h("span", { class: "muted" }, "nothing heard"),
          s.last_reply ? h("small", { class: "muted" }, s.last_reply) : null),
        h("td", {}, Object.entries(s.statuses || {}).sort((a, b) => (OK_STATUSES.has(a[0]) ? 1 : 0) - (OK_STATUSES.has(b[0]) ? 1 : 0))
          .map(([k, n]) => tag(`${statusText(k)}${n > 1 ? ` ×${n}` : ""}`, statusLevel(k)))));
    });
    const end = list.offset + (d.sessions || []).length;
    const pager = h("div", { class: "actions" },
      h("span", { class: "muted" }, d.total ? `${list.offset + 1}–${end} of ${d.total}` : "No conversations match."),
      h("button", { type: "button", disabled: !list.offset, onclick: () => { list.offset = Math.max(0, list.offset - (d.limit || 30)); drawList().catch((x) => toast(x.message, true)); } }, "Newer"),
      h("button", { type: "button", disabled: d.next_offset == null, onclick: () => { list.offset = d.next_offset; drawList().catch((x) => toast(x.message, true)); } }, "Older"));
    const exportQ = filterQuery(list.filters, 0, 0);
    main.replaceChildren(h("section", { class: "panel conv" },
      h("div", { class: "conv-head" }, h("h2", {}, "Conversations"),
        h("button", { type: "button", onclick: () => drawList().catch((x) => toast(x.message, true)) }, "Refresh"), liveBox(),
        h("a", { class: "conv-export", href: "api/conversations/export" + (exportQ ? "?" + exportQ : ""), download: "turns.jsonl" }, "Export JSONL"),
        h("a", { href: CONV + "/timers" }, "Timer history")),
      h("p", { class: "hint" }, "Each conversation is a device's turns within its follow-up window (a web chat's within 30 minutes). Red: an error, no reply, or cut off; amber: nothing heard, a false wake, cancelled.", retentionText(d.retention)),
      form,
      h("div", { class: "table-scroll" }, h("table", { class: "conv-table" },
        h("thead", {}, h("tr", {}, ["Started", "Device", "Room", "Turns", "Cost", "What was said", "Outcome"].map((x) => h("th", {}, x)))),
        h("tbody", {}, rows))),
      pager));
  }

  // ---------------------------------------------------------------- timer history
  async function drawTimers() {
    const d = await api("GET", "api/conversations/timers?limit=300");
    if (!alive) return;
    main.replaceChildren(h("section", { class: "panel conv" },
      h("div", { class: "conv-head" }, h("a", { href: CONV }, "← Conversations"), h("h2", {}, "Timer, alarm and reminder history"),
        h("button", { type: "button", onclick: () => drawTimers().catch((x) => toast(x.message, true)) }, "Refresh"), liveBox()),
      h("p", { class: "hint" }, `The latest ${(d.events || []).length} of ${d.total || 0} events.`),
      h("div", { class: "table-scroll" }, h("table", {},
        h("thead", {}, h("tr", {}, ["When", "Device", "Kind", "What", "Event"].map((x) => h("th", {}, x)))),
        h("tbody", {}, (d.events || []).map((e) => h("tr", {}, h("td", {}, when(e.at)), h("td", {}, e.device), h("td", {}, e.kind),
          h("td", {}, e.name, h("small", { class: "muted" }, ` ${e.item}`)), h("td", {}, timerText(e)))))))));
  }

  // ---------------------------------------------------------------- one conversation
  function turnView(t) {
    const problems = turnProblems(t);
    const level = turnLevel(t);
    const heard = (t.heard || "").trim();
    const partials = (t.partials || []).filter((p) => (p || "").trim());
    const who = speakerText(t.speaker);
    const user = t.wake?.announce ? null : h("div", { class: "msg me" + (heard ? "" : " conv-empty") },
      h("p", {}, heard || (partials.length ? `(partial) ${partials[partials.length - 1]}` : "nothing heard")),
      who ? h("p", { class: "who-line" }, who) : null);
    const tools = (t.tool_calls || []).map((c, i) => {
      const failed = !("result" in c) || (c.result && typeof c.result === "object" && c.result.error);
      return h("div", { class: "conv-tool" + (failed ? " conv-bad" : "") }, det(`${t.id}:tool:${i}`,
        h("span", {}, `🔧 ${c.name}`, h("small", { class: "muted" }, "result" in c ? ` ${c.ms ?? 0} ms` : " no result"), failed ? " ✗" : " ✓"),
        h("div", { class: "conv-kv" }, h("b", {}, "Arguments")), h("pre", { class: "conv-json" }, json(c.args)),
        h("div", { class: "conv-kv" }, h("b", {}, "Result")), h("pre", { class: "conv-json" }, "result" in c ? json(c.result) : "(never returned)")));
    });
    const bug = bugReport(t);
    const bugLine = bug ? h("p", { class: "conv-bug" }, "🐞 ",
      bug.url ? h("a", { href: bug.url, target: "_blank", rel: "noopener" }, `${bug.duplicate ? "Already filed as" : "Filed"} bug #${bug.number}`)
        : `${bug.duplicate ? "Already filed as" : "Filed"} bug #${bug.number}`,
      bug.reported ? h("span", { class: "muted" }, " about turn ",
        h("a", { href: CONV + "/" + encodeURIComponent(bug.session || ""), onclick: (e) => {
          const el = document.getElementById("turn-" + bug.reported);
          if (el) { e.preventDefault(); el.scrollIntoView({ behavior: "smooth", block: "center" }); }
        } }, h("code", {}, bug.reported))) : null) : null;
    const reply = (t.reply || "").trim();
    const agent = h("div", { class: "msg agent" + (reply ? "" : " conv-empty") }, h("p", {}, reply || "no reply"));
    const models = Object.entries(t.models || {}).map(([k, v]) => `${k}: ${typeof v === "string" ? v : json(v)}`).join(" · ");
    const usage = usageText(t.llm);
    const lat = latencyText(t.latency);
    const audio = [["in", t.audio_in, "Heard"], ["out", t.audio_out, "Said"]].filter(([, a]) => a).map(([, a, label]) =>
      h("div", { class: "conv-audio" }, h("span", { class: "muted" }, label), h("audio", { controls: true, preload: "none", src: "api/conversations/audio/" + encodeURIComponent(a) })));
    return h("article", { class: `conv-turn conv-${level}`, id: "turn-" + t.id },
      h("div", { class: "conv-meta" }, h("span", { class: `dot ${level}` }), h("b", {}, clock(t.started_at)), tag(statusText(t.status), statusLevel(t.status)),
        h("span", { class: "muted" }, wakeText(t.wake, t.brain)), h("code", {}, t.id)),
      problems.length ? h("ul", { class: "conv-problems" }, problems.map((p) => h("li", { class: `conv-${p.level}` }, p.text))) : null,
      user,
      bugLine,
      partials.length > 1 || (partials.length && heard && partials[partials.length - 1] !== heard)
        ? det(`${t.id}:partials`, `Partial transcripts (${partials.length})`, h("ol", { class: "conv-partials" }, partials.map((p) => h("li", {}, p)))) : null,
      tools,
      agent,
      h("div", { class: "conv-foot" },
        lat ? h("div", {}, h("b", {}, "Latency "), lat) : null,
        models ? h("div", {}, h("b", {}, "Models "), models) : null,
        usage ? h("div", {}, h("b", {}, "Usage "), usage) : null,
        t.cost && Object.keys(t.cost).length ? h("div", {}, h("b", {}, "Cost "), turnCostText(t.cost), t.user ? ` · for ${t.user}` : "") : null,
        t.ended ? h("div", { class: "conv-bad-text" }, h("b", {}, "Ended "), t.ended) : null,
        t.error ? h("div", { class: "conv-bad-text" }, h("b", {}, "Error "), t.error) : null,
        (t.llm || []).length ? det(`${t.id}:llm`, `Model responses (${t.llm.length})`, t.llm.map((r, i) =>
          h("pre", { class: "conv-json" }, `#${i + 1} ${json({ text: r.text, tool_calls: r.tool_calls, usage: r.usage })}`))) : null,
        det(`${t.id}:raw`, "Raw row", h("pre", { class: "conv-json" }, json(t))),
        audio));
  }

  async function drawConversation(id) {
    let d;
    try { d = await api("GET", "api/conversations/" + encodeURIComponent(id)); }
    catch (x) {
      if (x.status !== 404) throw x;
      main.replaceChildren(h("section", { class: "panel" }, h("a", { href: CONV }, "← Conversations"), h("p", {}, "That conversation isn't in the turn log.")));
      return;
    }
    if (!alive) return;
    const s = d.session;
    const items = timeline(d.turns, d.timers).map((x) => x.type === "turn" ? turnView(x.item)
      : h("p", { class: "conv-sys" }, `⏱ ${clock(x.at)} · ${timerText(x.item)}`));
    main.replaceChildren(h("section", { class: "panel conv" },
      h("div", { class: "conv-head" }, h("a", { href: CONV }, "← Conversations"),
        h("h2", {}, `${s.device}${s.room ? ` · ${s.room}` : ""}`),
        h("button", { type: "button", onclick: () => drawConversation(id).catch((x) => toast(x.message, true)) }, "Refresh"), liveBox(),
        h("a", { class: "conv-export", href: "api/conversations/export?" + new URLSearchParams({ session: id, source: "all" }), download: `${id}.jsonl` }, "Export JSONL")),
      h("p", { class: "muted" }, `${when(s.started_at)} to ${clock(s.last_at)} · ${s.turns} turn${s.turns === 1 ? "" : "s"}`,
        s.people?.length ? ` · ${s.people.join(", ")}` : "", s.brains?.length ? ` · ${s.brains.join(", ")}` : "",
        s.web_user ? ` · signed in as ${s.web_user}` : "", typeof s.usd === "number" ? ` · ${costText(s.usd)}` : "",
        " · ", h("code", {}, s.id)),
      h("div", { class: "conv-chat" }, items)));
  }

  await draw();
  schedule();
  return () => { alive = false; clearTimeout(timer); };
}
