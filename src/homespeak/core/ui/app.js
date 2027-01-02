// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Homespeak's web page. Plain modules, no build step. Every URL is relative (ingress later: plan 2.9).
import { mountDeviceEditor, mountDevicesList } from "./devices.js";
import { buttonLabel, earcon, hush, playWav, recordPhrase, startVoice, statusText, unlockAudio, whoText } from "./voice.js";
import { ELEVEN_KEYS, PREVIEW_MAX_TEXT, aboutForVoice, elevenSettings, previewError, previewLabel, previewProblem, previewTts,
  sampleText, takesTags } from "./voicepreview.js";
import { renderPeople } from "./people.js";
import { mountAddIntegration, mountIntegration, renderIntegrations } from "./integrations.js";
import { renderMcp } from "./mcp.js";
import { installCombos } from "./combo.js";
import { mountVoiceAccess } from "./voiceaccess.js";
import { anyUnsaved, clearUnsaved, saveControls, setUnsaved } from "./unsaved.js";
import { restartText } from "./restart.js";
import { mountConversations } from "./conversations.js";
import { historyEvals, mountAgentEvals } from "./agentevals.js";
import { SECTIONS, mountCost, mountMonthly, oldRoute, sectionOf } from "./reports.js";

// An agent's form is redrawn from the server when you pick another agent or leave the page: ask first when it has
// unsaved changes. (A device's unsaved draft is kept while you move around, so it needs no question.)
async function leaveAgentOk() {
  if (!anyUnsaved("agent:")) return true;
  const ok = await ask({ title: "Leave without saving?", text: "This agent has changes that aren't saved. Leaving drops them.",
    ok: "Leave without saving", danger: true });
  if (ok) clearUnsaved("agent:");
  return ok;
}
const main = document.getElementById("main");
const nav = document.getElementById("nav");
let state = { agent: null, csrf: "" };

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) el.append(c.nodeType ? c : String(c));
  return el;
}

function toast(text, bad = false) {
  const t = document.getElementById("toast");
  t.textContent = text; t.className = bad ? "bad" : ""; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.hidden = true), bad ? 8000 : 4000);
}

async function api(method, path, body) {
  const r = await fetch(path, {
    method, credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Homespeak": "1", "X-CSRF-Token": state.csrf },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (r.status === 401) { toSignIn(); throw new Error("sign in"); }
  const data = await r.json().catch(async () => ({ ok: false, error: await r.text().catch(() => r.statusText) }));
  if (!r.ok || data.ok === false) {
    const err = new Error(data.error || r.statusText);
    err.status = r.status;
    throw err;
  }
  return data;
}

function reloadNote(res) {
  const r = res.reload || {};
  if (res.saved && res.saved.unchanged) return "Nothing changed.";
  if (r.ok === false) return `Saved, but the voice engine didn't reload: ${r.error}`;
  if (r.pending) return "Saved. It applies when the conversation under way ends.";
  const more = (r.restart_needed_for || []).length
    ? ` Restart the voice engine for ${r.restart_needed_for.join(", ")} (Settings › Advanced › System).` : "";
  return "Saved and live: the next turn uses it." + more;
}

// ------------------------------------------------------------------ sign-in and dialogs
function toSignIn() { location.replace("signin" + location.hash); }

// In-page dialogs in place of the browser's prompt() and confirm(). Resolve to the value (or true), or null.
function ask({ title, text, items, label, value = "", pattern, hint, ok = "OK", danger = false }) {
  const dlg = document.getElementById("dialog");
  return new Promise((resolve) => {
    const inp = label ? h("input", { id: "dlg-in", value, required: true, autocomplete: "off", spellcheck: "false",
                                     pattern: pattern || null }) : null;
    const err = h("p", { class: "signin-err", role: "alert", hidden: true });
    const done = (v) => { dlg.close(); resolve(v); };
    const form = h("form", { method: "dialog", novalidate: true, onsubmit: (e) => {
        e.preventDefault();
        if (inp && !inp.checkValidity()) { err.textContent = hint || "Check the value."; err.hidden = false; inp.focus(); return; }
        done(inp ? inp.value.trim() : true);
      } },
      h("h2", {}, title), text ? h("p", {}, text) : null,
      items?.length ? h("ul", { class: "dlg-list" }, items.map((it) => h("li", {}, it))) : null,
      inp ? h("label", { for: "dlg-in" }, label) : null, inp, inp && hint ? h("p", { class: "hint" }, hint) : null, err,
      h("div", { class: "actions end" },
        h("button", { type: "button", onclick: () => done(null) }, "Cancel"),
        h("button", { class: danger ? "danger solid" : "primary" }, ok)));
    dlg.replaceChildren(form);
    dlg.onclose = () => resolve(null);
    dlg.onclick = (e) => { if (e.target === dlg) done(null); };
    dlg.showModal();
    (inp || form.querySelector("button.primary, button.danger"))?.focus();
  });
}

// ------------------------------------------------------------------ talk (chat with an agent)
// The browser is a device called "web": messages go through the voice engine's normal turn (same tools, safe mode
// and confirmations) and show in the turn log as web. Typed or by voice: tap the mic and talk (voice.js); the words
// show as they are heard and it sends when you stop. Replies stream in as text and, with "Speak replies" (on unless
// turned off), are spoken.
const talk = { agent: null, conversation: null, log: [], speak: localStorage.getItem("hs.speak") !== "0", busy: false,
  // "Local speech (testing)" (D155): this page's turns are heard and spoken on the server, never by ElevenLabs.
  // Also on with ?local_speech=1 in the address (for an agent's test run); kept for this browser.
  local: localStorage.getItem("hs.local_speech") === "1" || new URLSearchParams(location.search).get("local_speech") === "1" };
if (talk.local) localStorage.setItem("hs.local_speech", "1");
const localFlag = () => (talk.local ? { local_speech: true } : {});
const newConversation = () => { talk.conversation = crypto.randomUUID(); talk.log = []; };

async function showTalk() {
  const [{ agents }, who] = await Promise.all([api("GET", "api/agents"), api("GET", "api/chat/me").catch(() => null)]);
  if (!talk.agent || !agents.find((a) => a.name === talk.agent)) talk.agent = (agents.find((a) => a.default) || agents[0] || {}).name;
  if (!talk.conversation) newConversation();
  talk.stop?.();                       // a turn still open from before (another agent, a page change) goes
  const pick = h("select", { id: "talk-agent", onchange: (e) => { talk.agent = e.target.value; newConversation(); showTalk(); } },
    agents.map((a) => h("option", { value: a.name, selected: a.name === talk.agent }, a.name + (a.description ? ` · ${a.description}` : ""))));
  const speak = h("input", { type: "checkbox", id: "talk-speak", checked: talk.speak, onchange: (e) => {
    talk.speak = e.target.checked; localStorage.setItem("hs.speak", talk.speak ? "1" : "0"); } });
  const local = h("input", { type: "checkbox", id: "talk-local", checked: talk.local, onchange: (e) => {
    talk.local = e.target.checked; localStorage.setItem("hs.local_speech", talk.local ? "1" : "0"); } });
  const log = h("div", { class: "chat-log", role: "log", "aria-live": "polite" });
  const input = h("textarea", { id: "talk-text", rows: 1, placeholder: `Message ${talk.agent}`, maxlength: 1000,
    onkeydown: (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } },
    oninput: () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 160) + "px"; } });
  const sendBtn = h("button", { class: "primary", onclick: () => send() }, "Send");
  const bars = [h("i"), h("i"), h("i")];
  const mic = h("button", { class: "mic", type: "button", title: "Tap to talk", "aria-label": "Talk" }, h("span", { class: "bars" }, bars));
  const status = h("p", { class: "voice-status", role: "status", "aria-live": "polite" });
  const cancel = h("button", { class: "quiet", type: "button", hidden: true, onclick: () => voice.cancel() }, "Cancel");
  const statusRow = h("div", { class: "voice-row", hidden: true }, status, cancel);
  let me = null, it = null, last = null;
  const meter = (v) => bars.forEach((b, i) => (b.style.transform = v.phase === "listening" ? `scaleY(${0.35 + v.level * (i === 1 ? 1.6 : 1.1)})` : ""));
  const voice = startVoice({
    agent: () => talk.agent, conversation: () => talk.conversation, csrf: () => state.csrf, speak: () => talk.speak,
    localSpeech: () => talk.local,
    fetchSpeech: (text) => speech(talk.agent, text),
    onSpeechError: (x) => toast(`Couldn't speak it: ${x.message}`, true),
    onEvent: (ev) => { if (me && it) { onEvent(ev, me, it); render(); } },
    onState: (v) => {
      if (last && last.phase === v.phase && last.partial === v.partial && last.error === v.error) { meter(v); return; }  // the level alone
      last = v;
      const busy = v.phase !== "idle" && v.phase !== "error";
      if (v.phase === "starting" && !me) {
        me = { who: "me", text: "…", pending: true, voice: true };
        it = { who: "agent", agent: talk.agent, text: "", notes: [], pending: true };
        talk.log.push(me, it);
      }
      if (me && (v.phase === "idle" || v.phase === "error" || v.phase === "speaking")) {
        if (v.phase === "error" && me.heard && !it.text && !it.error) it.error = v.error;
        if (!me.heard && !it.text && !it.error) {
          talk.log = talk.log.filter((m) => m !== me && m !== it);          // cancelled, or nothing heard
          if (me.nothing && v.phase === "idle") toast("I didn't catch anything. Tap the mic and try again.");
        } else { me.pending = it.pending = false; }
        if (v.phase !== "speaking") { me = it = null; }
      }
      if (me && v.phase === "listening") me.text = v.partial || "Listening…";
      talk.busy = busy; sendBtn.disabled = busy;
      mic.className = `mic ${v.phase}`; mic.disabled = talk.typing;
      mic.setAttribute("aria-label", buttonLabel(v)); mic.title = statusText(v);
      meter(v);
      status.textContent = statusText(v); status.classList.toggle("bad", v.phase === "error");
      statusRow.hidden = v.phase === "idle";
      cancel.hidden = v.phase === "idle"; cancel.textContent = v.phase === "error" ? "Dismiss" : "Cancel";
      render();
    },
  });
  // a tap (click, so iOS counts it as the gesture that may start the microphone and the audio), or Enter / Space
  mic.addEventListener("click", () => voice.tap());
  const render = () => {
    log.replaceChildren(...(talk.log.length ? talk.log.map(bubble) : [h("div", { class: "chat-empty" },
      h("p", {}, `Ask ${talk.agent} anything you'd ask at the nightstand: the lights, the weather, what's on the calendar.`),
      h("p", { class: "hint" }, "House changes follow the same rules as by voice: safe mode, and a confirmation where one is needed.")) ]));
    log.scrollTop = log.scrollHeight;
  };
  talk.render = render;
  async function send() {
    const text = input.value.trim();
    if (!text || talk.busy) return;
    input.value = ""; input.style.height = "auto";
    await run({ text });
    input.focus();
  }
  async function run({ text }) {
    unlockAudio();                       // still inside the tap or key press: the reply may be spoken on iOS too
    talk.busy = talk.typing = true; sendBtn.disabled = mic.disabled = true;
    const me = { who: "me", text, pending: false };
    const it = { who: "agent", agent: talk.agent, text: "", notes: [], pending: true };
    talk.log.push(me, it); render();
    try {
      const r = await fetch("api/chat", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-Homespeak": "1", "X-CSRF-Token": state.csrf },
        body: JSON.stringify({ agent: talk.agent, text, conversation: talk.conversation, ...localFlag() }),
      });
      if (r.status === 401) { toSignIn(); return; }
      if (!r.ok) throw new Error((await r.json().catch(() => null))?.error || await r.text().catch(() => r.statusText));
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let i;
        while ((i = buf.indexOf("\n")) >= 0) { onEvent(JSON.parse(buf.slice(0, i)), me, it); buf = buf.slice(i + 1); }
        render();
      }
    } catch (x) { it.error = x.message; }
    finally {
      it.pending = me.pending = false; talk.busy = talk.typing = false; sendBtn.disabled = mic.disabled = false; render();
      if (talk.speak && it.text && !it.error) play(it);
    }
  }
  render();
  main.replaceChildren(h("div", { class: "panel chat" },
    h("div", { class: "chat-head" },
      h("label", { for: "talk-agent" }, "Talk to"), pick,
      h("label", { class: "check" }, speak, "Speak replies"),
      h("label", { class: "check", title: "For testing: what you say is heard, and replies are spoken, on the server (Parakeet and Supertonic), never by ElevenLabs, so tests spend no credit." }, local, "Local speech (testing)"),
      who ? h("span", { class: "hint signed-in", title: who.person ? "The agents take you as this person on this page, typed or spoken. Your voice is checked too, and shown under what you said." : "This sign-in isn't one of the people in voice.yaml (phones: people: logins:), so the agents only know you by voice here." },
        who.person ? `Signed in as ${who.say}` : `Signed in as ${who.user}, not linked to a person`) : null,
      h("button", { class: "quiet", onclick: () => { voice.cancel(); newConversation(); render(); input.focus(); } }, "New conversation")),
    log,
    statusRow,
    h("div", { class: "chat-compose" }, input, mic, sendBtn)));
  talk.stop = () => voice.cancel();
  if (!matchMedia("(pointer: coarse)").matches) input.focus();      // no keyboard popping up over the mic on a phone
}

function onEvent(ev, me, it) {
  if (ev.t === "partial") me.text = ev.text || "…";
  else if (ev.t === "heard") { me.text = ev.text || "(nothing heard)"; me.heard = !!ev.text; me.nothing = !ev.text; me.pending = false; }
  else if (ev.t === "delta") it.text += ev.text;
  else if (ev.t === "who") me.who_line = whoText(ev);
  else if (ev.t === "tool") it.notes.push({ name: ev.name, args: ev.args });
  else if (ev.t === "wait") { it.waiting = true; if (talk.speak) earcon(); }      // a slow tool (#59)
  else if (ev.t === "tool_result") {
    const n = [...it.notes].reverse().find((x) => x.name === ev.name && x.ok === undefined) || {};
    Object.assign(n, { ok: ev.ok, refused: ev.refused, confirm: ev.needs_confirmation });
  } else if (ev.t === "done") { if (ev.text && !it.text) it.text = ev.text; it.turn = ev.turn; it.ended = ev.ended; }
  else if (ev.t === "error") it.error = ev.message;
}

const TOOL_NAMES = { ha_control: "changed a device", ha_state: "checked a device", ha_list: "listed devices", web_search: "searched the web",
  get_weather: "checked the weather", get_calendar_events: "read the calendar", play_music: "played music", music_control: "controlled music",
  get_time: "checked the time", add_to_shopping_list: "added to the shopping list", read_shopping_list: "read the shopping list",
  remove_from_shopping_list: "removed from the shopping list", get_briefing: "made a briefing" };

function bubble(m) {
  if (m.who === "me") return h("div", { class: "msg me" + (m.pending ? " pending" : "") }, h("p", {}, m.text),
    m.who_line ? h("p", { class: "who-line" }, m.who_line) : null);
  const notes = m.notes.map((n) => h("li", { class: n.refused ? "bad" : n.confirm ? "warn" : "" },
    n.refused ? (/safe mode/i.test(n.refused) ? n.refused : `Safe mode: ${n.refused}`) : n.confirm ? "Waiting for your yes" : (TOOL_NAMES[n.name] || n.name.replaceAll("_", " ")) + (n.ok === false ? " (failed)" : "")));
  const playBtn = m.text && !m.pending ? h("button", { class: "quiet play", title: `Play in ${m.agent}'s voice`, "aria-label": `Play in ${m.agent}'s voice`,
    onclick: () => play(m) }, m.playing ? "Playing…" : "▶ Play") : null;
  return h("div", { class: "msg agent" + (m.pending ? " pending" : "") },
    h("div", { class: "who" }, m.agent, playBtn),
    notes.length ? h("ul", { class: "notes" }, notes) : null,
    m.text ? h("p", {}, m.text) : m.pending && m.waiting ? h("p", { class: "muted" }, "One moment…")
      : m.pending ? h("p", { class: "dots", "aria-label": "Thinking" }, h("span"), h("span"), h("span")) : null,
    m.ended && !m.text ? h("p", { class: "muted" }, "Conversation ended.") : null,
    m.error ? h("p", { class: "signin-err" }, m.error) : null);
}

// The agent's voice saying `text`, as a WAV (ArrayBuffer).
async function speech(agent, text) {
  const r = await fetch("api/chat/speak", { method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Homespeak": "1", "X-CSRF-Token": state.csrf },
    body: JSON.stringify({ agent, text, ...localFlag() }) });
  if (!r.ok) throw new Error((await r.json().catch(() => null))?.error || r.statusText);
  return r.arrayBuffer();
}

let playingMsg = null;
async function play(m) {
  unlockAudio();
  if (playingMsg) { playingMsg.playing = false; hush(); }
  playingMsg = m; m.playing = true; talk.render?.();
  try { await playWav(await speech(m.agent, m.text)); }
  catch (x) { toast(`Couldn't play it: ${x.message}`, true); }
  finally { m.playing = false; if (playingMsg === m) playingMsg = null; talk.render?.(); }
}

// Settings > Voices enrollment: tap the button and read the phrase; it stops by itself when you stop talking (or tap
// again). The same microphone and processing as Talk (voice.js recordPhrase), so the voiceprint hears what the page's
// turns will send: 16 kHz mono PCM, what a nightstand sends.
function micButton(onDone) {
  const bars = [h("i"), h("i"), h("i")];
  const btn = h("button", { class: "mic", type: "button", title: "Tap to record", "aria-label": "Tap to record" }, h("span", { class: "bars" }, bars));
  let signal = null;
  const level = (l) => bars.forEach((b, i) => (b.style.transform = `scaleY(${0.35 + l * (i === 1 ? 1.4 : 0.9)})`));
  btn.addEventListener("click", async () => {
    if (signal) { signal.stop?.(); return; }               // a second tap: done reading
    signal = {};
    btn.classList.add("listening"); btn.setAttribute("aria-label", "Tap when done"); btn.title = "Tap when done";
    let pcm = null;
    try { pcm = await recordPhrase({ signal, onLevel: level }); }
    catch (x) { toast(x.message, true); }
    finally {
      signal = null; btn.classList.remove("listening"); bars.forEach((b) => (b.style.transform = ""));
      btn.setAttribute("aria-label", "Tap to record"); btn.title = "Tap to record";
    }
    if (pcm) onDone(pcm);
  });
  btn.cancel = () => signal?.cancel?.();
  return btn;
}

// ------------------------------------------------------------------ agents
let ttsCatalogCache = null;

async function showAgents() {
  const { agents, options } = await api("GET", "api/agents");
  if (!state.agent || !agents.find((a) => a.name === state.agent)) state.agent = (agents.find((a) => a.default) || agents[0] || {}).name;
  const list = h("ul", { class: "list" }, agents.map((a) => h("li", {},
    h("button", { class: a.name === state.agent ? "on" : "", onclick: async () => { if (a.name === state.agent || !(await leaveAgentOk())) return; state.agent = a.name; showAgents(); } },
      a.name, a.default ? h("span", { class: "tag" }, " default") : "")),
  ));
  const add = h("button", { onclick: async () => {
      const name = await ask({ title: "New agent", text: `It starts as a copy of ${state.agent}; change its persona and voice after.`,
        label: "Name", pattern: "[a-z0-9][a-z0-9_\\-]{0,31}", hint: "Lowercase letters, digits, - and _.", ok: "Create agent" });
      if (!name) return;
      try { const r = await api("POST", "api/agents", { name, copy_from: state.agent }); state.agent = name; toast(reloadNote(r)); showAgents(); }
      catch (x) { toast(x.message, true); }
    } }, "New agent");
  const a = agents.find((x) => x.name === state.agent);
  const initialTts = ttsCatalogCache || options.tts || { vendors: {} };
  const form = a ? agentForm(a, options, initialTts) : null;
  main.replaceChildren(h("div", { class: "layout" },
    h("div", {}, h("h2", {}, "Agents"), list, h("div", { class: "actions" }, add)),
    form ? form.el : h("p", { class: "muted" }, "No agents yet.")));
  if (form) {
    const activeName = a.name;
    api("GET", "api/settings/tts-voices").then((live) => {
      ttsCatalogCache = live;
      if (state.agent === activeName && form.el.isConnected) form.updateVoices(live);
    }).catch(() => {});
  }
}

const CUSTOM = "__custom__";

function agentForm(a, options, ttsCatalog) {
  const s = a.settings || {};
  const tts = s.tts || {}, llm = s.llm || {}, lines = s.lines || {};
  const brainsMap = options.brains || {};
  const modes = (options.modes && options.modes.length)
    ? options.modes
    : [{ id: "standard", label: "Standard (STT → LLM → TTS)",
         models: Object.entries(brainsMap).map(([n, b]) => ({ brain: n, model: b.model || "", label: b.model || n, default: n === options.brain })) }];
  const modeById = Object.fromEntries(modes.map((m) => [m.id, m]));
  const defaultMode = options.default_mode || modes[0].id;
  const savedBrainKind = s.brain && brainsMap[s.brain] ? brainsMap[s.brain].kind : null;
  const initialMode = savedBrainKind === "realtime" && modeById.realtime ? "realtime" : (modeById[defaultMode] ? defaultMode : modes[0].id);

  const description = h("input", { value: s.description || "", placeholder: "What this agent is for" });
  const humanName = h("input", { value: s.human_name || "", placeholder: "friend" });
  const persona = h("textarea", { spellcheck: "true" }, a.persona);

  // ---- Mode & Model
  const modeSelect = h("select", {}, modes.map((m) => h("option", { value: m.id, selected: m.id === initialMode }, m.label)));
  const modelSelect = h("select", {});
  const customModelInput = h("input", { value: llm.model || "", placeholder: "OpenRouter model id, e.g. anthropic/claude-sonnet-5.5" });
  const customModelWrap = h("div", { class: "custom-field", hidden: true }, h("label", {}, "Custom model ID"), customModelInput);
  const effortSelect = h("select", {}, [
    { v: "", l: "Server default" }, { v: "low", l: "Low" }, { v: "medium", l: "Medium" }, { v: "high", l: "High" },
  ].map((o) => h("option", { value: o.v, selected: (llm.effort || "") === o.v }, o.l)));
  const effortWrap = h("div", {}, h("label", {}, "Reasoning effort"), effortSelect);
  const realtimeVoiceNote = h("p", { class: "hint", hidden: true },
    "Realtime mode uses the model's built-in voice for live conversation; the voice below is used for announcements and reminders.");

  function initialModelSelection(modeId) {
    const m = modeById[modeId];
    if (!m) return "";
    if (modeId === "realtime") {
      return m.models.some((x) => x.brain === s.brain) ? s.brain : (m.models[0]?.brain || "");
    }
    if (llm.model) {
      const hit = m.models.find((x) => x.model === llm.model);
      if (hit) return hit.default && defaultMode === "standard" ? "" : hit.brain;
      return CUSTOM;
    }
    if (s.brain && m.models.some((x) => x.brain === s.brain)) {
      return s.brain === options.brain && defaultMode === "standard" ? "" : s.brain;
    }
    return defaultMode === "standard" ? "" : (m.models[0]?.brain || "");
  }

  function syncModeUI(useInitial = false) {
    const modeId = modeSelect.value;
    const m = modeById[modeId] || modes[0];
    const prev = useInitial ? initialModelSelection(modeId) : modelSelect.value;
    const opts = [];
    if (modeId === "standard" && defaultMode === "standard") {
      opts.push(h("option", { value: "" }, `Server default — ${options.default_brain_label || options.brain}`));
    }
    for (const item of m.models) {
      if (modeId === "standard" && defaultMode === "standard" && item.default) continue;
      opts.push(h("option", { value: item.brain }, item.label));
    }
    if (modeId === "standard") opts.push(h("option", { value: CUSTOM }, "Custom model ID…"));
    modelSelect.replaceChildren(...opts);
    const values = opts.map((o) => o.value);
    modelSelect.value = values.includes(prev) ? prev : (values[0] ?? "");
    const isStd = modeId === "standard";
    effortWrap.hidden = !isStd;
    customModelWrap.hidden = !(isStd && modelSelect.value === CUSTOM);
    realtimeVoiceNote.hidden = isStd;
  }

  modeSelect.addEventListener("change", () => syncModeUI(false));
  modelSelect.addEventListener("change", () => {
    const isCustom = modeSelect.value === "standard" && modelSelect.value === CUSTOM;
    customModelWrap.hidden = !isCustom;
    if (isCustom) customModelInput.focus();
  });

  // ---- Voice (friendly dropdowns; raw ID hidden unless Custom voice ID… is chosen)
  let catalog = ttsCatalog || { vendors: {} };
  const initialVendor = tts.vendor || (tts.voice ? "elevenlabs" : "");
  const vendorSelect = h("select", {},
    h("option", { value: "", selected: initialVendor === "" }, "Server default"),
    (options.tts_vendors || ["elevenlabs", "fish"]).map((v) =>
      h("option", { value: v, selected: initialVendor === v }, (catalog.vendors?.[v]?.label) || (v === "fish" ? "Fish Audio" : v === "elevenlabs" ? "ElevenLabs" : v))));
  const voiceSelect = h("select", {});
  const customVoiceInput = h("input", { value: tts.voice || "", placeholder: "Paste a voice or reference ID", autocomplete: "off", spellcheck: "false" });
  const customVoiceWrap = h("div", { class: "custom-field", hidden: true }, h("label", {}, "Custom voice ID"), customVoiceInput);
  const ttsModelSelect = h("select", {});
  const customTtsModelInput = h("input", { value: tts.model || "", placeholder: "e.g. eleven_flash_v2_5 or s2.1-pro-free", autocomplete: "off", spellcheck: "false" });
  const customTtsModelWrap = h("div", { class: "custom-field", hidden: true }, h("label", {}, "Custom voice model"), customTtsModelInput);
  const voiceWrap = h("div", {}, h("label", {}, "Voice"), voiceSelect);
  const ttsModelWrap = h("div", {}, h("label", {}, "Voice model"), ttsModelSelect);
  const voiceHint = h("p", { class: "hint" }, "");
  // ---- ElevenLabs delivery (D95, D96): how the voice sounds (told to the agent), its settings, audio tags
  const aboutInput = h("textarea", { rows: 2, maxlength: 300, "aria-label": "How this voice sounds",
    placeholder: "Filled in from ElevenLabs when you pick a voice" });
  aboutInput.value = tts.about || "";
  const voiceNum = (k, label) => h("input", { type: "number", min: "0", max: "1", step: "0.05", value: tts[k] ?? "",
    "aria-label": label });
  const stabilityInput = voiceNum("stability", "Stability");
  const similarityInput = voiceNum("similarity_boost", "Similarity");
  const styleInput = voiceNum("style", "Style");
  const tagsInput = h("input", { type: "checkbox", checked: !!tts.tags });
  const styleWrap = h("div", {}, h("label", {}, "Style"), styleInput);
  const tagsNote = h("span", { class: "hint" }, "");
  const elevenWrap = h("div", { class: "eleven-delivery", hidden: true },
    h("label", {}, "How this voice sounds ", h("span", { class: "tag" }, "told to the agent")), aboutInput,
    h("div", { class: "row" },
      h("div", {}, h("label", {}, "Stability"), stabilityInput),
      h("div", {}, h("label", {}, "Similarity"), similarityInput),
      styleWrap),
    h("p", { class: "hint" }, "Blank uses the voice's own saved setting. Eleven v4 uses stability and similarity only; lower stability is more expressive."),
    h("label", { class: "check" }, tagsInput, "Audio tags: the agent may add [laughs], [sighs], [whispers]… now and then. ", tagsNote));
  const ttsModelNow = () => (ttsModelSelect.value === CUSTOM ? customTtsModelInput.value.trim() : ttsModelSelect.value);
  const elevenVoice = (id) => (catalog.vendors?.elevenlabs?.voices || []).find((v) => v.id === id) || {};
  let lastAbout = elevenVoice(tts.voice).about || "";
  const elevenNow = () => elevenSettings({ about: aboutInput.value, stability: stabilityInput.value,
    similarity: similarityInput.value, style: styleInput.value, tags: tagsInput.checked, model: ttsModelNow() });
  function syncEleven() {
    elevenWrap.hidden = vendorSelect.value !== "elevenlabs";
    const model = ttsModelNow();
    styleWrap.hidden = model.startsWith("eleven_v4");
    tagsInput.disabled = !takesTags(model);
    tagsNote.textContent = takesTags(model) ? "Never shown on screens or kept in the history." : "Needs an Eleven v3 or v4 voice model.";
    const saved = elevenVoice(selectedVoiceId).settings || {};
    stabilityInput.placeholder = saved.stability ?? "voice's own";
    similarityInput.placeholder = saved.similarity_boost ?? "voice's own";
    styleInput.placeholder = saved.style ?? "voice's own";
  }
  function pickedElevenVoice() {
    const about = elevenVoice(selectedVoiceId).about || "";
    aboutInput.value = aboutForVoice(aboutInput.value, lastAbout, about);
    lastAbout = about;
    syncEleven();
  }

  let selectedVoiceId = tts.voice || "";
  let selectedTtsModel = tts.model || "";
  let voiceIsCustom = false;
  let ttsModelIsCustom = false;

  function populateVoiceDropdowns(keepCurrent = true) {
    const vendor = vendorSelect.value;
    const isDefault = !vendor;
    voiceWrap.hidden = isDefault;
    ttsModelWrap.hidden = isDefault;
    if (isDefault) {
      customVoiceWrap.hidden = true;
      customTtsModelWrap.hidden = true;
      voiceHint.textContent = "Uses the server default voice for this agent.";
      return;
    }
    voiceHint.textContent = "If this voice is unavailable (missing API key or outage), the server default voice speaks instead.";
    const info = catalog.vendors?.[vendor] || { voices: [], models: [] };
    const voices = info.voices || [];
    const voiceOpts = voices.map((v) => h("option", { value: v.id }, v.label || v.name || v.id));
    voiceOpts.push(h("option", { value: CUSTOM }, "Custom voice ID…"));
    voiceSelect.replaceChildren(...voiceOpts);

    if (voiceIsCustom) {
      voiceSelect.value = CUSTOM;
    } else if (keepCurrent && selectedVoiceId && voices.some((v) => v.id === selectedVoiceId)) {
      voiceSelect.value = selectedVoiceId;
    } else if (keepCurrent && selectedVoiceId) {
      voiceSelect.value = CUSTOM;
      customVoiceInput.value = selectedVoiceId;
      voiceIsCustom = true;
    } else if (voices.length) {
      voiceSelect.value = voices[0].id;
      selectedVoiceId = voices[0].id;
    } else {
      voiceSelect.value = CUSTOM;
      voiceIsCustom = true;
    }
    customVoiceWrap.hidden = voiceSelect.value !== CUSTOM;

    const models = info.models || [{ id: "", label: "Server default" }];
    const modelOpts = models.map((m) => h("option", { value: m.id }, m.label));
    modelOpts.push(h("option", { value: CUSTOM }, "Custom model…"));
    ttsModelSelect.replaceChildren(...modelOpts);
    if (ttsModelIsCustom) {
      ttsModelSelect.value = CUSTOM;
    } else if (models.some((m) => m.id === selectedTtsModel)) {
      ttsModelSelect.value = selectedTtsModel;
    } else if (selectedTtsModel) {
      ttsModelSelect.value = CUSTOM;
      customTtsModelInput.value = selectedTtsModel;
      ttsModelIsCustom = true;
    } else {
      ttsModelSelect.value = models[0]?.id ?? "";
      selectedTtsModel = ttsModelSelect.value;
    }
    customTtsModelWrap.hidden = ttsModelSelect.value !== CUSTOM;
    syncEleven();
  }

  vendorSelect.addEventListener("change", () => {
    voiceIsCustom = false;
    ttsModelIsCustom = false;
    const v = vendorSelect.value;
    if (v === initialVendor) {
      selectedVoiceId = tts.voice || "";
      selectedTtsModel = tts.model || "";
    } else {
      selectedVoiceId = "";
      selectedTtsModel = "";
    }
    customVoiceInput.value = selectedVoiceId;
    customTtsModelInput.value = selectedTtsModel;
    populateVoiceDropdowns(v === initialVendor);
  });
  voiceSelect.addEventListener("change", () => {
    voiceIsCustom = voiceSelect.value === CUSTOM;
    if (!voiceIsCustom) {
      selectedVoiceId = voiceSelect.value;
    } else {
      customVoiceInput.value = selectedVoiceId;
    }
    customVoiceWrap.hidden = !voiceIsCustom;
    if (voiceIsCustom) customVoiceInput.focus();
    pickedElevenVoice();
  });
  customVoiceInput.addEventListener("input", () => { selectedVoiceId = customVoiceInput.value.trim(); });
  ttsModelSelect.addEventListener("change", () => {
    ttsModelIsCustom = ttsModelSelect.value === CUSTOM;
    if (!ttsModelIsCustom) {
      selectedTtsModel = ttsModelSelect.value;
    } else {
      customTtsModelInput.value = selectedTtsModel;
    }
    customTtsModelWrap.hidden = !ttsModelIsCustom;
    if (ttsModelIsCustom) customTtsModelInput.focus();
    syncEleven();
  });
  customTtsModelInput.addEventListener("input", () => { selectedTtsModel = customTtsModelInput.value.trim(); syncEleven(); });

  // ---- Voice preview (D66): the voice as the form has it now, saved or not, says a short sample
  const extra = Object.fromEntries(Object.entries(tts).filter(([k]) => !["vendor", "voice", "model"].includes(k)));
  const currentTts = () => {
    const t = previewTts({
      vendor: vendorSelect.value,
      voice: voiceSelect.value === CUSTOM ? customVoiceInput.value : voiceSelect.value,
      model: ttsModelSelect.value === CUSTOM ? customTtsModelInput.value : ttsModelSelect.value,
      extra, savedVendor: initialVendor,
    });
    if (t.vendor === "elevenlabs") {          // the form's own delivery settings, as they are now
      const { about, tags, ...nums } = elevenNow();
      Object.assign(t, nums);
    }
    return t;
  };
  const sampleInput = h("input", { value: sampleText(a.name, humanName.value || s.human_name), maxlength: PREVIEW_MAX_TEXT,
    "aria-label": "Sample to speak", autocomplete: "off" });
  let sampleEdited = false, signedInWho = "";
  sampleInput.addEventListener("input", () => { sampleEdited = true; });
  const setSampleWho = (who) => { if (!sampleEdited) sampleInput.value = sampleText(a.name, who); };
  humanName.addEventListener("input", () => { if (!signedInWho) setSampleWho(humanName.value); });
  api("GET", "api/chat/me").then((me) => {
    signedInWho = (me && (me.say || me.person)) || "";
    if (signedInWho) setSampleWho(signedInWho);
  }).catch(() => {});
  const previewStatus = h("p", { class: "hint preview-status", role: "status", "aria-live": "polite" });
  let previewPhase = "idle", previewRun = 0;
  const previewBtn = h("button", { type: "button", class: "quiet play preview-voice", title: "Hear this voice say the sample" }, previewLabel("idle"));
  const setPreview = (phase, note = "", bad = false) => {
    previewPhase = phase;
    previewBtn.textContent = previewLabel(phase);
    previewBtn.setAttribute("aria-label", phase === "playing" ? "Stop the preview" : "Preview this voice");
    previewStatus.textContent = note;
    previewStatus.classList.toggle("bad", bad);
  };
  previewBtn.addEventListener("click", async () => {
    unlockAudio();                                   // in the tap itself, or iPhone Safari won't play it later
    if (previewPhase !== "idle") { previewRun++; hush(); setPreview("idle"); return; }
    const body = { agent: a.name, tts: currentTts(), text: sampleInput.value.trim() };
    const problem = previewProblem(body.tts, body.text);
    if (problem) { setPreview("idle", problem, true); return; }
    const run = ++previewRun;
    setPreview("loading", "Asking the voice to say it…");
    try {
      const r = await fetch("api/chat/voice-preview", { method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-Homespeak": "1", "X-CSRF-Token": state.csrf },
        body: JSON.stringify(body) });
      if (r.status === 401) { toSignIn(); return; }
      if (!r.ok) {
        const d = await r.json().catch(async () => ({ error: await r.text().catch(() => "") }));
        throw new Error(previewError(r.status, d.error));
      }
      const wav = await r.arrayBuffer();
      if (run !== previewRun) return;                // stopped while it was loading
      setPreview("playing", "");
      await playWav(wav);
      if (run === previewRun) setPreview("idle");
    } catch (x) {
      if (run === previewRun) setPreview("idle", x.message, true);
    }
  });
  const previewWrap = h("div", { class: "voice-preview" },
    h("label", {}, "Preview"),
    h("div", { class: "preview-row" }, previewBtn, sampleInput),
    previewStatus);

  // ---- Static lines: clean optional [Event] -> [Text] table
  const lineEvents = (options.line_events && options.line_events.length)
    ? options.line_events
    : [
        { key: "alert", label: "Timer / Alarm alert", placeholder: "Optional — default: ringing sound + announcement ({text})" },
        { key: "reminder", label: "Reminder", placeholder: "Optional — default: chime + reminder ({text})" },
      ];
  const lineInputs = {};
  const lineRows = lineEvents.map((ev) => {
    const inp = h("input", { value: lines[ev.key] || "", placeholder: ev.placeholder || "Optional — leave blank for default" });
    const clr = h("button", { type: "button", class: "quiet line-clear", disabled: !inp.value.trim(),
      title: `Clear ${ev.label} static line`, onclick: () => { inp.value = ""; clr.disabled = true; inp.focus(); } }, "Clear");
    inp.addEventListener("input", () => { clr.disabled = !inp.value.trim(); });
    lineInputs[ev.key] = inp;
    return h("tr", {},
      h("td", { class: "line-event" }, ev.label),
      h("td", {}, h("div", { class: "line-cell" }, inp, clr)));
  });

  syncModeUI(true);
  populateVoiceDropdowns(true);

  const doSave = async () => {
      const modeId = modeSelect.value;
      let brainVal = "";
      let llmVal = {};
      if (modeId === "realtime") {
        brainVal = modelSelect.value;
      } else {
        if (modelSelect.value === CUSTOM) {
          brainVal = (s.brain && brainsMap[s.brain]?.kind !== "realtime") ? s.brain : "";
          llmVal = { model: customModelInput.value.trim(), effort: effortSelect.value };
        } else {
          brainVal = modelSelect.value;
          llmVal = { effort: effortSelect.value };
        }
      }
      const vendorVal = vendorSelect.value;
      let ttsVal = {};
      if (vendorVal) {
        const voiceVal = voiceSelect.value === CUSTOM ? customVoiceInput.value.trim() : voiceSelect.value;
        const ttsModelVal = ttsModelSelect.value === CUSTOM ? customTtsModelInput.value.trim() : ttsModelSelect.value;
        const keepExtra = vendorVal === initialVendor ? extra : {};
        ttsVal = { ...keepExtra, vendor: vendorVal, voice: voiceVal, model: ttsModelVal };
        for (const k of ELEVEN_KEYS) delete ttsVal[k];
        if (vendorVal === "elevenlabs") Object.assign(ttsVal, elevenNow());
      }
      const linesVal = {};
      for (const [k, inp] of Object.entries(lineInputs)) {
        const v = inp.value.trim();
        if (v) linesVal[k] = v;
      }
      const settings = {
        description: description.value,
        human_name: humanName.value,
        brain: brainVal,
        tts: ttsVal,
        llm: llmVal,
        lines: linesVal,
      };
      controls.busy(true);
      try {
        const r = await api("PUT", `api/agents/${encodeURIComponent(a.name)}`, { settings, persona: persona.value });
        controls.set(false);
        setUnsaved(`agent:${a.name}`, false);
        toast(reloadNote(r));
        if (!(r.saved && r.saved.unchanged)) state.evalsOffer = a.name;     // the evals panel offers a run (#2)
        showAgents();
      }
      catch (x) { toast(x.message, true); }
      finally { controls.busy(false); }
    };
  // Save is enabled, with "Unsaved changes" beside it, once something in the form changed (the preview's sample
  // text isn't part of the agent). It sits in the form's header and at its end; nothing floats over the page.
  const controls = saveControls({
    h,
    onSave: doSave,
    onDiscard: () => { controls.set(false); setUnsaved(`agent:${a.name}`, false); showAgents(); },
  });
  setUnsaved(`agent:${a.name}`, false);
  const del = h("button", { class: "danger", disabled: a.default || a.used_by.length > 0, onclick: async () => {
      if (!await ask({ title: `Delete ${a.name}?`, text: "Its history stays, so it can be restored.", ok: "Delete agent", danger: true })) return;
      try { const r = await api("DELETE", `api/agents/${encodeURIComponent(a.name)}`); state.agent = null; toast(reloadNote(r)); showAgents(); }
      catch (x) { toast(x.message, true); }
    } }, "Delete");
  const hist = h("div", {}, h("p", { class: "muted" }, "Loading history…"));
  const histEvals = historyEvals(h);
  const evalsPanel = mountAgentEvals({ h, api, toast, name: a.name, justSaved: state.evalsOffer === a.name,
                                       onRuns: histEvals.fill });
  state.evalsOffer = null;
  loadHistory(hist, `agents/${a.name}.`, histEvals.decorate);
  const el = h("div", {},
    h("div", { class: "panel" },
      h("div", { class: "panel-head" },
        h("div", {}, h("h2", {}, a.name, a.default ? h("span", { class: "tag" }, " default") : ""),
        a.default
          ? h("p", { class: "hint" }, "Answers on every device that doesn't pick its own, and on Talk.")
          : h("button", { class: "btn-sm", title: "Answer on every device that doesn't pick its own assistant, and on Talk", onclick: async () => {
              try { const r = await api("PUT", "api/default-agent", { agent: a.name }); toast(reloadNote(r)); showAgents(); }
              catch (x) { toast(x.message, true); }
            } }, "Make default")),
        controls.render()),
      h("label", {}, "Description"), description,
      h("h3", {}, "Persona"),
      h("p", { class: "hint" }, "Who the agent is and how they talk. {rules} is where the shared base prompt goes (the house, the tools, safety: it ships with the code and can't be loosened here); {human} is the default name below (overridden automatically when speaker recognition matches a voice)."),
      persona,
      h("div", { class: "row" }, h("div", {}, h("label", {}, "Default name ({human})"), humanName)),
      h("h3", {}, "Model & mode"),
      h("div", { class: "row" },
        h("div", {}, h("label", {}, "Mode"), modeSelect),
        h("div", {}, h("label", {}, "Model"), modelSelect),
        effortWrap),
      customModelWrap,
      h("p", { class: "hint" }, "Every model call goes through ", h("a", { href: "#settings/integrations/openrouter" }, "OpenRouter"),
        ". Standard runs speech-to-text, LLM, and text-to-speech; Realtime uses speech-to-speech directly."),
      h("h3", {}, "Voice"),
      realtimeVoiceNote,
      h("div", { class: "row" },
        h("div", {}, h("label", {}, "Speech provider"), vendorSelect),
        voiceWrap,
        ttsModelWrap),
      h("p", { class: "hint" }, "Only the voice providers set up under Integrations show here. ",
        h("a", { href: "#settings/integrations/add/voice" }, "Add a voice provider"), "."),
      customVoiceWrap,
      customTtsModelWrap,
      elevenWrap,
      voiceHint,
      previewWrap,
      h("h3", {}, "Static lines ", h("span", { class: "tag" }, "optional")),
      h("p", { class: "hint" }, "Spoken directly by TTS when an event fires without calling the LLM. Leave an event blank or clear it to use its default behavior (e.g. alarms and timers play their ringing sound; reminders play a chime). Use {text} for the event text and {human} for the speaker's name."),
      h("table", { class: "lines-table" },
        h("thead", {}, h("tr", {}, h("th", {}, "Event"), h("th", {}, "Text"))),
        h("tbody", {}, lineRows)),
      h("div", { class: "actions" }, controls.render(), del)),
    evalsPanel,
    h("div", { class: "panel" }, h("h2", {}, "History"), hist));
  const markDirty = (e) => {
    if (e.target === sampleInput || e.target.closest?.(".voice-preview")) return;
    controls.set(true);
    setUnsaved(`agent:${a.name}`, true);
  };
  el.addEventListener("input", markDirty);
  el.addEventListener("change", markDirty);
  return {
    el,
    updateVoices(nextCatalog) {
      if (!nextCatalog || !nextCatalog.vendors) return;
      catalog = nextCatalog;
      populateVoiceDropdowns(true);
    },
  };
}

// `decorate(entry)`, if given, adds to an entry's summary line (the agent page: its evals run, #2).
async function loadHistory(box, prefix, decorate = null) {
  try {
    const { history } = await api("GET", `api/history?path=${encodeURIComponent(prefix)}`);
    if (!history.length) { box.replaceChildren(h("p", { class: "muted" }, "No saves yet.")); return; }
    box.replaceChildren(...history.map((e) => h("details", {},
      h("summary", {}, `${e.when.replace("T", " ").replace("Z", " UTC")} · ${e.who} · ${e.what}`, decorate ? decorate(e) : ""),
      Object.entries(e.diff).map(([p, d]) => diffBlock(d || `${p}: no change in text`)),
      h("div", { class: "actions" }, h("button", { onclick: async () => {
          if (!await ask({ title: "Restore this version?", text: "The current one stays in the history.", ok: "Restore" })) return;
          try { const r = await api("POST", `api/history/${e.id}/restore`); toast(reloadNote(r)); route(); }
          catch (x) { toast(x.message, true); }
        } }, "Restore this version")))));
  } catch (x) { box.replaceChildren(h("p", { class: "muted" }, x.message)); }
}

function diffBlock(text) {
  return h("pre", { class: "diff" }, text.split("\n").map((l) =>
    h("span", { class: l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : "" }, l + "\n")));
}

// ------------------------------------------------------------------ devices
let activeUnmount = null;

function navigate(hash) {
  if (location.hash === hash) route();
  else location.hash = hash;
}

// #devices/<id> is a device's page, #devices/<id>/screen its Screen Designer (ids are encoded, so "/" is the split).
async function showDevices(sub = "") {
  const [deviceId, view = ""] = sub.split("/").map((part) => { try { return decodeURIComponent(part); } catch { return part; } });
  if (deviceId) {
    activeUnmount = await mountDeviceEditor({ h, api, toast, ask, main, navigate, deviceId, loadHistory, view: view === "screen" ? "screen" : "" });
  } else {
    activeUnmount = await mountDevicesList({ h, api, toast, ask, main, navigate });
  }
}

// ------------------------------------------------------------------ settings
// Keys that aren't an integration's (Settings > Integrations has those), in plain words; the variable names show.
const INTEGRATION_KEYS = ["OPENROUTER_API_KEY", "ELEVENLABS_API_KEY", "FISH_AUDIO_API_KEY", "HA_URL", "HA_TOKEN", "HA_SCREENS_TOKEN",
  "TOMTOM_API_KEY", "FASTMAIL_CALDAV_USERNAME", "FASTMAIL_CALDAV_PASSWORD", "IMMICH_API_KEY", "IMMICH_KEY_URL",
  "GITHUB_ISSUES_TOKEN"];
const SIGNIN = [
  { name: "Admin password", what: "For this page (user admin) when single sign-on isn't used", keys: ["ADMIN_PASSWORD"], labels: ["New password"],
    replace: "Change the password" },
];
const ADVANCED = [
  { name: "Screens over MQTT", what: "Only for screens not yet on the Homespeak link", keys: ["MQTT_HOST", "MQTT_USERNAME", "MQTT_PASSWORD"],
    labels: ["Broker host", "Username", "Password"] },
  { name: "Hand-set device tokens", what: "Devices set up before pairing existed (name=sha256,…)", keys: ["DEVICE_TOKENS"] },
  { name: "API tokens", what: "For scripts calling Homespeak's agent API (name=sha256[:scopes],…)", keys: ["API_TOKENS"] },
  { name: "Single sign-on secret", what: "The OIDC client's secret", keys: ["OIDC_CLIENT_SECRET"] },
];

function serviceRow(svc, secrets, reload) {
  const known = svc.keys.filter((k) => secrets[k]);
  if (!known.length) return null;
  const from = known.map((k) => secrets[k].from);
  const fromEnv = from.some((f) => f === "environment");
  const allSet = from.every((f) => f !== "missing");
  const status = fromEnv && allSet ? "Set on the server" : allSet ? "Saved" : from.some((f) => f !== "missing") ? "Partly set up" : "Not set up";
  const inputs = known.map((k, i) => h("input", {
    type: "password", autocomplete: "new-password", "aria-label": svc.labels?.[i] || `${svc.name} key`,
    placeholder: svc.labels?.[i] || (secrets[k].from === "missing" ? "Paste the key" : "Paste the new key"),
  }));
  const save = h("button", { type: "button", onclick: async () => {
    const filled = known.map((k, i) => [k, inputs[i].value]).filter(([, v]) => v);
    if (!filled.length) { toast("Nothing to save: paste a value first.", true); return; }
    save.disabled = true;
    try {
      let note = "";
      for (const [k, v] of filled) note = (await api("PUT", `api/settings/secrets/${k}`, { value: v })).note;
      toast(`Saved. ${note.charAt(0).toUpperCase()}${note.slice(1)}.`);
      reload();
    } catch (x) { toast(x.message, true); save.disabled = false; }
  } }, "Save");
  return h("div", { class: "svc", "data-svc": svc.id || null },
    h("div", {}, h("strong", {}, svc.name), h("div", { class: "hint" }, svc.what)),
    h("span", { class: "status" + (allSet ? " ok" : "") }, status),
    h("details", {},
      h("summary", {}, status === "Not set up" ? "Add a key" : svc.replace || (svc.keys.length > 1 ? "Replace" : "Replace the key")),
      h("div", { class: "key-row" }, ...inputs, save),
      h("p", { class: "hint" }, "Saved on the server and never shown again.",
        fromEnv ? " This one is set on the server itself (its environment), which wins over a value saved here." : "",
        " ", h("span", { class: "mono" }, known.join(", ")))));
}

async function showSettings() {
  const [{ secrets }, house] = await Promise.all([
    api("GET", "api/settings/secrets"),
    api("GET", "api/settings/household").catch(() => null),
  ]);
  const reload = () => showSettings().catch((x) => toast(x.message, true));
  const rows = (list) => list.map((svc) => serviceRow(svc, secrets, reload)).filter(Boolean);
  // an integration's keys (and HA_URL, HA_SCREENS_TOKEN, IMMICH_KEY_URL) are on its page under Integrations
  const listed = new Set([...SIGNIN, ...ADVANCED].flatMap((s) => s.keys).concat(INTEGRATION_KEYS));
  const others = Object.keys(secrets).filter((k) => !listed.has(k))
    .map((k) => ({ name: k, what: secrets[k].what, keys: [k] }));

  const people = h("section", { class: "panel" }, h("h2", {}, "People"), h("p", { class: "hint" }, "Loading…"));
  const integrations = h("section", { class: "panel", id: "integrations-panel" }, h("h2", {}, "Integrations"), h("p", { class: "hint" }, "Checking each one…"));
  const mcp = h("section", { class: "panel", id: "mcp-panel" }, h("h2", {}, "MCP servers"), h("p", { class: "hint" }, "Loading…"));
  const system = h("div", {}, h("p", { class: "hint" }, "Loading…"));
  let systemLoaded = false;
  main.replaceChildren(
    h("div", { class: "page-head" }, h("div", {}, h("h1", { class: "page-title" }, "Settings"),
      h("p", { class: "hint" }, "For the whole house. Each device has its own page under Devices."))),
    household(house),
    people,
    integrations,
    mcp,
    h("section", { class: "panel" }, h("h2", {}, "Sign-in"), ...rows(SIGNIN)),
    h("details", { class: "panel advanced-panel", ontoggle: (e) => {
      if (!e.target.open || systemLoaded) return;
      systemLoaded = true;
      systemStatus(system);
    } },
    h("summary", {}, h("strong", {}, "Advanced"), h("span", { class: "hint" }, " · screens over MQTT, device and API tokens, system status, restart")),
    ...rows([...ADVANCED, ...others]),
    h("h3", {}, "System"), system),
  );
  renderIntegrations(integrations, { h, api }).catch((x) => {
    integrations.replaceChildren(h("h2", {}, "Integrations"), h("p", {}, h("span", { class: "dot bad" }), x.message));
  });
  renderMcp(mcp, { h, api, toast }).catch((x) => {
    mcp.replaceChildren(h("h2", {}, "MCP servers"), h("p", {}, h("span", { class: "dot bad" }), x.message));
  });
  renderPeople(people, { h, api, toast, ask, micButton, reloadNote, csrf: () => state.csrf }).catch((x) => {
    people.replaceChildren(h("h2", {}, "People"), h("p", {}, h("span", { class: "dot bad" }), x.message));
  });
}

function household(house) {
  const box = h("section", { class: "panel" }, h("h2", {}, "Household"));
  if (!house) { box.append(h("p", { class: "hint" }, "Couldn't read the house settings.")); return box; }
  const start = h("input", { type: "time", id: "night-start", value: house.night.start, "aria-label": "Night starts" });
  const end = h("input", { type: "time", id: "night-end", value: house.night.end, "aria-label": "Night ends" });
  const controls = saveControls({ h, onSave: async () => {
    controls.busy(true);
    try {
      await api("PUT", "api/settings/night", { start: start.value, end: end.value });
      toast(`Night is now ${start.value} to ${end.value}.`);
      controls.set(false);
      setUnsaved("settings:night", false);
    } catch (x) { toast(x.message, true); }
    controls.busy(false);
  } });
  for (const inp of [start, end]) inp.addEventListener("input", () => { controls.set(true); setUnsaved("settings:night", true); });
  box.append(
    h("p", {}, "Devices that don't pick their own assistant use ", h("strong", {}, agentTitle(house.default_agent)), ". ",
      h("a", { href: "#settings/agents" }, "Change on the Agents page"), "."),
    h("label", { for: "night-start" }, "Night hours"),
    h("div", { class: "night-row" }, start, h("span", { class: "hint" }, "to"), end, controls.render()),
    h("p", { class: "hint" }, "Wake chimes play at their night volume then."),
  );
  return box;
}

const agentTitle = (name) => (name === "default" ? "Default" : name.charAt(0).toUpperCase() + name.slice(1));

async function systemStatus(box) {
  try {
    const d = await api("GET", "api/devices");
    const v = d.voice;
    const up = (s) => (s >= 86400 ? `${Math.floor(s / 86400)} d ${Math.floor((s % 86400) / 3600)} h` : s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min` : `${Math.floor(s / 60)} min`);
    const fact = (label, ok, text) => [h("dt", {}, label), h("dd", {}, h("span", { class: "status" + (ok ? " ok" : "") }, text))];
    box.replaceChildren(h("dl", { class: "facts" },
      ...fact("Voice engine", !!v, v ? `Running · up ${up(v.uptime_s || 0)}` : "Not answering"),
      ...fact("Home Assistant", !!v?.ha, v?.ha ? `Connected · ${v.entities} entities` : v ? "Not connected" : "Unknown (the voice engine isn't answering)"),
      ...fact("Screen engine", !!d.screens_engine, d.screens_engine ? "Running" : "Not answering"),
      ...(v?.tls_pin ? [h("dt", {}, "Certificate pin"), h("dd", {}, h("code", {}, v.tls_pin))] : [])),
      restartVoice(box, v));
  } catch (x) {
    box.replaceChildren(h("p", {}, h("span", { class: "dot bad" }), x.message));
  }
}

// Restart the voice engine (#3): a key or a device change it reads only at start. It waits until no device has a
// conversation under way or a timer or alarm ringing, then the supervisor starts it again.
function restartVoice(box, v) {
  const note = h("p", { class: "hint", role: "status", "aria-live": "polite" });
  const btn = h("button", { type: "button", disabled: !v, onclick: async () => {
    if (!await ask({ title: "Restart the voice engine?",
      text: "It waits until no device is in a conversation and no timer or alarm is ringing, then restarts. Devices and screens reconnect on their own.",
      ok: "Restart" })) return;
    btn.disabled = true;
    let res;
    try { res = await api("POST", "api/voice-engine/restart"); }
    catch (x) { toast(x.message, true); btn.disabled = false; return; }
    note.textContent = restartText(res);
    const before = v.uptime_s || 0, t0 = Date.now();
    // back when it answers again with a fresh uptime; give up after the longest wait (an alarm rings up to 10 minutes)
    const poll = async () => {
      if (!box.isConnected) return;
      let now = null;
      try { now = (await api("GET", "api/devices")).voice; } catch { /* restarting */ }
      if (now && (now.uptime_s || 0) < before + (Date.now() - t0) / 1000 - 5) { toast("The voice engine restarted."); systemStatus(box); return; }
      if (Date.now() - t0 > 12 * 60 * 1000) { note.textContent = "The voice engine hasn't restarted yet. Check the server's log."; btn.disabled = false; return; }
      setTimeout(poll, 3000);
    };
    setTimeout(poll, 3000);
  } }, "Restart the voice engine");
  return h("div", { class: "actions" }, btn, note);
}

// ------------------------------------------------------------------ routing
const pages = { talk: showTalk, devices: showDevices, settings: showSettings };
const subnav = document.getElementById("subnav");
let lastHash = location.hash;

// Reports and Settings have pages of their own (#141): a row of them under the bar, the open one marked.
function drawSubnav(tab, sub) {
  const section = SECTIONS[tab];
  subnav.hidden = !section;
  if (!section) { subnav.replaceChildren(); return; }
  const on = sectionOf(tab, sub);
  subnav.replaceChildren(...section.map((p) => h("a", { href: p.hash, class: p.id === on ? "on" : null,
    "aria-current": p.id === on ? "page" : null }, p.title)));
}

async function route() {
  const moved = oldRoute(location.hash);       // #agents, #conversations...: where they live now
  if (moved !== null) { history.replaceState(null, "", moved); }
  if (location.hash !== lastHash && (lastHash || "").startsWith("#settings/agents") && !(await leaveAgentOk())) {
    history.replaceState(null, "", lastHash || "#settings/agents");
    return;
  }
  if (location.hash !== lastHash && lastHash === "#settings/voice-access" && anyUnsaved("voice-access")) {
    const ok = await ask({ title: "Leave without saving?", text: "Voice access has changes that aren't saved. Leaving drops them.",
      ok: "Leave without saving", danger: true });
    if (!ok) { history.replaceState(null, "", lastHash); return; }
    clearUnsaved("voice-access");
  }
  lastHash = location.hash;
  talk.stop?.(); talk.stop = null;     // leaving Talk mid-turn: the mic goes off and the turn is dropped
  if (typeof activeUnmount === "function") {
    try { activeUnmount(); } finally { activeUnmount = null; }
  }
  let me;
  try { me = await (await fetch("api/me", { credentials: "same-origin" })).json(); } catch { me = {}; }
  if (!me.user) { toSignIn(); return; }
  state.csrf = me.csrf || "";
  nav.hidden = false;
  const rawHash = (location.hash || "#talk").slice(1);
  const slash = rawHash.indexOf("/");
  const tab = slash >= 0 ? rawHash.slice(0, slash) : rawHash;
  const sub = slash >= 0 ? rawHash.slice(slash + 1) : "";   // still encoded: showDevices splits it, then decodes
  if (tab === "screens") {
    location.replace(sub ? `#devices/${sub}` : "#devices");
    return;
  }
  main.style.maxWidth = tab === "devices" && sub.endsWith("/screen") ? "1500px" : tab === "devices" && sub ? "1380px"
    : tab === "reports" ? "1300px" : "";
  for (const a of nav.querySelectorAll("a")) a.classList.toggle("on", a.dataset.tab === tab);
  drawSubnav(tab, sub);
  const [page, ...rest] = sub.split("/");
  try {
    if (tab === "devices") await showDevices(sub);
    else if (tab === "reports" && page === "cost") activeUnmount = await mountCost({ h, api, toast, main, navigate });
    else if (tab === "reports" && page === "monthly") activeUnmount = await mountMonthly({ h, api, toast, main, navigate });
    else if (tab === "reports") activeUnmount = await mountConversations({ h, api, toast, main, navigate, sub: rest.join("/") });
    else if (tab === "settings" && page === "agents") await showAgents();
    else if (tab === "settings" && sub === "voice-access") activeUnmount = await mountVoiceAccess({ h, api, toast, main, reloadNote });
    else if (tab === "settings" && sub.startsWith("integrations/")) {
      const [, first = "", type = "", provider = ""] = sub.split("/").map((x) => { try { return decodeURIComponent(x); } catch { return x; } });
      if (first === "add") await mountAddIntegration({ h, api, toast, main, navigate, type, provider });
      else await mountIntegration({ h, api, toast, ask, main, navigate, id: first });
    }
    else await (pages[tab] || showTalk)();
  } catch (x) { if (x.message !== "sign in") toast(x.message, true); }
}
window.addEventListener("hashchange", route);
document.getElementById("logout").addEventListener("click", async () => { try { await api("POST", "api/logout"); } finally { toSignIn(); } });
installCombos(document);
// Sticky things below the app's bar (an editor's header with Save, the designer's page list and preview) sit under
// it at its real height, which changes when the nav wraps.
const appHead = document.querySelector("header");
if (appHead && typeof ResizeObserver !== "undefined") {
  new ResizeObserver(() => document.documentElement.style.setProperty("--app-head", `${appHead.offsetHeight}px`)).observe(appHead);
}
route();
