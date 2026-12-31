// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import { test } from "node:test";
import assert from "node:assert/strict";
import { bugReport, filterQuery, latencyText, retentionText, speakerText, statusLevel, timeline, timerText, turnLevel, turnProblems, usageText,
  usageTotals, wakeText } from "../../src/homespeak/core/ui/conversations.js";

const turn = (o) => ({ id: "t", started_at: 1000, updated_at: 1000, status: "ok", heard: "hi", reply: "Hello.",
  partials: [], tool_calls: [], wake: {}, ...o });

test("a report a bug turn links its issue and the turn it reported (#160)", () => {
  const r = (result) => turn({ tool_calls: [{ name: "report_bug", args: {}, result }] });
  assert.deepEqual(bugReport(r({ ok: true, number: 150, url: "https://github.com/TaskTask/homespeak/issues/150",
    reported_turn: "t0", reported_session: "s-1" })),
  { number: 150, url: "https://github.com/TaskTask/homespeak/issues/150", duplicate: false, reported: "t0", session: "s-1" });
  assert.equal(bugReport(r({ ok: true, number: 7, url: "javascript:alert(1)" })).url, "");     // only github.com links
  assert.equal(bugReport(r({ ok: true, number: 7, url: "http://github.com/x" })).url, "");
  assert.equal(bugReport(r({ ok: true, duplicate: true, number: 150, url: "" })).duplicate, true);
  assert.equal(bugReport(r({ ok: false, not_set_up: true })), null);
  assert.equal(bugReport(turn({})), null);
  // "report a bug" drafts (no number) and "yes" posts it as file_bug (D145): the link is on the yes turn
  assert.equal(bugReport(r({ ok: true, draft: true, title: "Voice: bug", body: "..." })), null);
  const yes = turn({ tool_calls: [{ name: "file_bug", args: {}, result: { ok: true, number: 151,
    url: "https://github.com/TaskTask/homespeak/issues/151", reported_turn: "t0" } }] });
  assert.equal(bugReport(yes).number, 151);
  assert.equal(bugReport(turn({ tool_calls: [{ name: "cancel_bug", args: {}, result: { ok: true, dropped: true } }] })), null);
});

test("a turn that worked has no problems", () => {
  assert.deepEqual(turnProblems(turn({}), 1001), []);
  assert.equal(turnLevel(turn({}), 1001), "ok");
});

test("failed and odd turns say what is wrong, worst first", () => {
  const p = (o, now = 1001) => turnProblems(turn(o), now).map((x) => `${x.level}:${x.text}`);
  assert.deepEqual(p({ status: "no_reply", reply: "" }), ["bad:heard words, no reply and no action"]);
  assert.deepEqual(p({ status: "error", error: "RuntimeError: boom" }), ["bad:error: RuntimeError: boom"]);
  assert.deepEqual(p({ status: "ended", ended: "disconnected", error: "cancelled" }), ["bad:cut short: disconnected"]);
  assert.deepEqual(p({ status: "interrupted", ended: "server_stopped" }), ["bad:interrupted: server_stopped"]);
  assert.deepEqual(p({ status: "no_speech", heard: "", reply: "", error: "no speech" }), ["warn:woke, but nothing was heard"]);
  assert.deepEqual(p({ status: "false_wake", heard: "", reply: "" }), ["warn:false wake: the wake check rejected it"]);
  assert.deepEqual(p({ status: "in_progress" }), ["warn:in progress"]);
  assert.match(p({ status: "in_progress" }, 1000 + 900)[0], /^bad:stuck in progress \(15 min/);
  assert.deepEqual(p({ heard: "", partials: ["turn of"], status: "no_speech", reply: "" }),
    ["warn:woke, but nothing was heard", "warn:only a partial transcript, no final"]);
  assert.deepEqual(p({ tool_calls: [{ name: "ha_control", args: {} }] }), ["bad:tool ha_control never returned"]);
  assert.deepEqual(p({ tool_calls: [{ name: "ha_control", result: { error: "no such light" } }] }), ["warn:tool ha_control: no such light"]);
  assert.deepEqual(p({ status: "ok", wake: { verify: { passed: false, mode: "log" } } }), ["warn:the wake check failed this wake (log mode)"]);
  assert.equal(turnLevel(turn({ status: "no_reply", reply: "" }), 1001), "bad");
  assert.equal(statusLevel("announce"), "ok");
  assert.equal(statusLevel("cancelled"), "warn");
  assert.equal(statusLevel("error"), "bad");
});

test("wake, speaker, latency and usage lines", () => {
  assert.equal(wakeText({ word: "hey_jarvis", score: 0.912, verify: { passed: true, score: 0.8, mode: "log" } }, "chain-haiku"),
    "wake hey_jarvis 0.91 · wake check passed 0.80 [log] · chain-haiku");
  assert.equal(wakeText({ exchange: 2 }), "follow-up #2");
  assert.equal(wakeText({ web: true, mic: true, stream: true, agent: "rocky" }), "web chat (mic, streamed), agent rocky");
  assert.equal(wakeText({ announce: true, alert: true }, "announce"), "timer announcement");
  assert.equal(wakeText({ verify: { passed: false, mode: "enforce" }, missed_cue: true }), "wake check REJECTED [enforce] · missed cue played");
  assert.equal(wakeText({ verify: { passed: false, score: 0.02, threshold: 0.05, mode: "log" } }),
    "wake check REJECTED 0.020 (needs 0.050) [log]");
  assert.equal(wakeText({ verify: { passed: null, reason: "short_preroll", pre_ms: 416, score: 0, threshold: 0.05, mode: "enforce" } }),
    "wake check no verdict (short_preroll 416 ms) 0.000 (needs 0.050) [enforce]");
  assert.equal(speakerText({ person: "jordan", score: 0.71 }), "jordan 0.71");
  assert.equal(speakerText({ reason: "low_score", best: "sam", score: 0.4 }), "not sure (sam 0.40 low_score)");
  assert.equal(speakerText({ signed_in: "jordan", as: "jordan", via: "sign-in" }), "jordan (sign-in)");
  assert.equal(speakerText({}), "");
  assert.equal(latencyText({ end_of_speech_to_done: 1300.4, stt_final: 200 }), "STT final 200 ms · to done 1300 ms");
  const llm = [{ usage: { prompt_tokens: 100, completion_tokens: 20 } }, { usage: { prompt_tokens: 120, completion_tokens: 5, cost: 0.0012 } }];
  assert.deepEqual(usageTotals(llm), { prompt_tokens: 220, completion_tokens: 25, cost: 0.0012 });
  assert.equal(usageText(llm), "prompt 220 · completion 25 · cost 0.0012");
  assert.equal(usageText([]), "");
});

test("filters become the query string", () => {
  assert.equal(filterQuery({ device: "voice-left", status: "problems", q: " lamp " }, 30, 30),
    "device=voice-left&status=problems&q=lamp&offset=30&limit=30");
  const q = new URLSearchParams(filterQuery({ from: "2026-12-01T08:00" }, 0, 0));
  assert.equal(q.get("since"), String(Math.floor(new Date("2026-12-01T08:00").getTime() / 1000)));
  assert.equal(q.get("limit"), null);
  assert.equal(filterQuery({ from: "not a date" }, 0, 0), "");
});

test("a conversation's turns and timer events in time order", () => {
  const items = timeline([{ started_at: 10, id: "a" }, { started_at: 30, id: "b" }],
    [{ at: 20, event: "created" }, { at: 30, event: "rang" }]);
  assert.deepEqual(items.map((x) => `${x.type}@${x.at}`), ["turn@10", "timer@20", "turn@30", "timer@30"]);
  assert.equal(timerText({ kind: "timer", name: "pasta timer", event: "created", detail: {} }), "pasta timer set");
  assert.equal(timerText({ kind: "timer", name: "pasta timer", event: "extended", detail: { added_s: 60 } }), "pasta timer extended by 60 s");
  assert.equal(timerText({ kind: "reminder", name: "bins", event: "spoken", detail: {} }), 'reminder "bins" spoken');
  assert.equal(timerText({ kind: "alarm", name: "6:30 AM alarm", event: "expired", detail: {} }), "6:30 AM alarm rang out unanswered");
});

// ------------------------------------------------------------------ the page itself, on a tiny stand-in DOM
class El {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {}; this.listeners = {}; this.className = ""; this.value = ""; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(k, f) { this.listeners[k] = f; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  querySelectorAll(sel) { const out = []; const walk = (e) => { for (const c of e.children || []) { if (c.tagName && c.tagName.toLowerCase() === sel) out.push(c); walk(c); } }; walk(this); return out; }
  contains() { return false; }
  get text() { return this.children.map((c) => (typeof c === "string" ? c : c.text)).join(""); }
}
function setup() {
  globalThis.document = { createElement: (t) => new El(t), activeElement: null };
  globalThis.localStorage = { getItem: () => "0", setItem() {} };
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

test("the list and a conversation render, with the failures marked", async () => {
  const { mountConversations } = await import("../../src/homespeak/core/ui/conversations.js");
  const { h, main } = setup();
  const sessions = { ok: true, total: 2, limit: 30, offset: 0, next_offset: null, devices: ["voice-left"], rooms: ["bedroom"],
    statuses: ["ok", "error"], sessions: [
      { id: "s-1", device: "voice-left", room: "bedroom", started_at: 1000, last_at: 1010, turns: 2, statuses: { ok: 1, no_reply: 1 }, problems: 1, first_heard: "lamp off", last_reply: "Done." },
      { id: "s-2", device: "web", room: "", started_at: 900, last_at: 900, turns: 1, statuses: { ok: 1 }, problems: 0, first_heard: "hi", last_reply: "Hi.", web_user: "admin" }] };
  const detail = { ok: true, session: { id: "s-1", device: "voice-left", room: "bedroom", started_at: 1000, last_at: 1010, turns: 2, people: ["jordan"], brains: ["chain"] },
    timers: [{ at: 1005, kind: "timer", name: "pasta timer", event: "created", detail: {} }],
    turns: [turn({ id: "t1", wake: { word: "hey_jarvis", score: 0.9 }, speaker: { person: "jordan", score: 0.7 }, partials: ["lamp", "lamp of"], heard: "lamp off",
                   tool_calls: [{ id: "a", name: "ha_control", args: { target: "lamp" }, result: { ok: true }, ms: 40 }],
                   llm: [{ text: "", tool_calls: [], usage: { prompt_tokens: 10 } }], latency: { end_of_speech_to_done: 900 }, audio_in: "t1.in.wav", audio_out: "t1.out.wav" }),
            turn({ id: "t2", started_at: 1010, status: "no_reply", heard: "and the fan", reply: "" }),
            turn({ id: "t3", started_at: 1020, heard: "report a bug", reply: "Filed bug 150.", tool_calls: [{ id: "bug", name: "report_bug", args: {}, ms: 300,
              result: { ok: true, number: 150, url: "https://github.com/TaskTask/homespeak/issues/150", reported_turn: "t2", reported_session: "s-1" } }] })] };
  const calls = [];
  const api = async (m, path) => { calls.push(path); return path.startsWith("api/conversations?") ? sessions : detail; };
  const nav = [];
  const unmount = await mountConversations({ h, api, toast: (x) => { throw new Error(x); }, main, navigate: (x) => nav.push(x), sub: "" });
  assert.match(calls[0], /^api\/conversations\?limit=30/);
  const rows = find(main, (e) => e.tagName === "TR" && (e.className || "").includes("conv-row"));
  assert.equal(rows.length, 2);
  assert.match(rows[0].className, /conv-warn|conv-bad/);
  assert.match(rows[1].className, /conv-ok/);
  rows[0].listeners.click();
  assert.deepEqual(nav, ["#reports/conversations/s-1"]);
  unmount();

  const { h: h2, main: main2 } = setup();
  const off = await mountConversations({ h: h2, api, toast: (x) => { throw new Error(x); }, main: main2, navigate() {}, sub: "s-1" });
  const turns = find(main2, (e) => e.tagName === "ARTICLE");
  assert.equal(turns.length, 3);
  const bugLink = find(turns[2], (e) => e.tagName === "A" && (e.attrs.href || "").startsWith("https://"));
  assert.equal(bugLink.length, 1);
  assert.equal(bugLink[0].attrs.href, "https://github.com/TaskTask/homespeak/issues/150");
  assert.match(turns[2].text, /Filed bug #150 about turn t2/);
  assert.match(turns[0].className, /conv-ok/);
  assert.match(turns[1].className, /conv-bad/);
  assert.match(turns[1].text, /heard words, no reply/);
  assert.match(turns[0].text, /ha_control/);
  assert.match(turns[0].text, /jordan 0\.70/);
  const audio = find(main2, (e) => e.tagName === "AUDIO").map((a) => a.attrs.src);
  assert.deepEqual(audio, ["api/conversations/audio/t1.in.wav", "api/conversations/audio/t1.out.wav"]);
  assert.ok(find(main2, (e) => (e.className || "") === "conv-sys").length === 1);
  off();
});

test("the list says how long text and audio are kept (item 275)", () => {
  assert.equal(retentionText({ text_days: 90, audio_days: 14, promoted_kept: true }),
    " Text is kept 90 days, audio 14 days; a turn promoted to an eval case keeps both.");
  assert.equal(retentionText({ text_days: null, audio_days: 1, promoted_kept: false }), " Text is kept for good, audio 1 day.");
  assert.equal(retentionText(undefined), "");
  assert.equal(retentionText({}), "");
});
