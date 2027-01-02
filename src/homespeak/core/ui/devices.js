// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Clean-room MIT unified Devices List & Full-Page Device Editor for Homespeak.
// Each logical device has 0-or-1 Voice and 0-or-1 Display, uses Home Assistant Area terminology,
// and embeds the MIT Screen Designer directly inside the Display section.

import { can, capsFacts, keptNote, shown as capShown, unconfirmedNote } from "./caps.js";
import { BOARDS, TYPE_LABELS, blankScreenDoc, mountScreenDesigner, pageThumbnail, renderBrightnessEditor } from "./screens.js";
import { pairedTokensSection, pairingPanel } from "./pairing.js";
import { saveControls, setUnsaved } from "./unsaved.js";

function slugify(text) {
  return String(text || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^[^a-z0-9]+|[-_]+$/g, "")
    .slice(0, 64);
}

function num(value, fallback) {
  if (typeof value === "number" && !Number.isNaN(value)) return value;
  if (typeof value === "string" && value.trim() !== "" && !Number.isNaN(Number(value))) return Number(value);
  return fallback;
}

function saveSummary(res) {
  if (res.saved && res.saved.unchanged) return { text: "Nothing changed.", bad: false };
  const notes = [];
  let bad = false;
  if (res.reload) {
    if (res.reload.ok === false) {
      notes.push(`voice engine did not reload: ${res.reload.error}`);
      bad = true;
    } else if (res.reload.pending) {
      notes.push("voice changes apply when the active conversation ends");
    } else if ((res.reload.restart_needed_for || []).length) {
      notes.push(`restart voice engine for ${res.reload.restart_needed_for.join(", ")}`);
    }
  }
  if (res.screens && res.screens.ok === false) {
    notes.push(`screen engine did not reload: ${res.screens.error}`);
    bad = true;
  }
  if (!notes.length) return { text: "Saved and live.", bad: false };
  return { text: `Saved (${notes.join("; ")}).`, bad };
}

function renderAreaControl({ h, value, areasInfo, onChange, id = "" }) {
  const wrap = h("div", { class: "area-control" });
  const areaNames = (areasInfo?.areas || []).map((a) => a.name).filter(Boolean);
  let current = value || "";
  let customMode = areaNames.length === 0;

  function draw() {
    if (customMode) {
      const inp = h("input", {
        id: id || null,
        value: current,
        placeholder: "e.g. Bedroom, Office, Kitchen",
        oninput: (e) => {
          current = e.target.value;
          onChange(current.trim());
        },
      });
      const backBtn = areaNames.length
        ? h(
            "button",
            {
              type: "button",
              class: "quiet btn-sm",
              onclick: () => {
                customMode = false;
                draw();
              },
            },
            "Pick from Home Assistant",
          )
        : null;
      const hintText = areaNames.length
        ? "Enter a custom Area name, or switch back to Home Assistant Areas."
        : "Home Assistant is offline — enter an Area name manually.";
      wrap.replaceChildren(
        h("div", { class: "area-input-row" }, inp, backBtn),
        h("p", { class: "hint" }, hintText),
      );
      return;
    }

    const opts = [...areaNames];
    if (current && !opts.some((n) => n.toLowerCase() === current.toLowerCase())) {
      opts.unshift(current);
    }
    const sel = h(
      "select",
      {
        id: id || null,
        onchange: (e) => {
          if (e.target.value === "__custom__") {
            customMode = true;
            draw();
            return;
          }
          current = e.target.value;
          onChange(current);
        },
      },
      h("option", { value: "", selected: !current }, "(No area)"),
      ...opts.map((name) =>
        h("option", { value: name, selected: current.toLowerCase() === name.toLowerCase() }, name),
      ),
      h("option", { value: "__custom__" }, "Custom area…"),
    );
    const sourceHint = areasInfo?.source === "snapshot"
      ? "Areas from cached Home Assistant snapshot (HA offline)."
      : null;
    // replaceChildren(null) would print "null": only pass the hint when there is one
    wrap.replaceChildren(sel, ...(sourceHint ? [h("p", { class: "hint" }, sourceHint)] : []));
  }

  draw();
  return wrap;
}

function toggleSwitch({ h, checked, label, onchange, id, ariaLabel }) {
  return h(
    "label",
    { class: "switch-label", for: id || null },
    h("input", { id: id || null, type: "checkbox", class: "switch-input", checked: !!checked, onchange,
                 "aria-label": label ? null : (ariaLabel || null) }),
    h("span", { class: "switch-track", "aria-hidden": "true" }),
    label ? h("span", { class: "switch-text" }, label) : null,
  );
}

// ------------------------------------------------------------------ status in words (Devices list and editor)
// One status per device: the worst thing about it (docs/ux/2026-12-18-ux-pass.md).
export function deviceStatus(dev) {
  if (dev.display.enabled && dev.display.error) return { cls: "attn", text: "Needs attention: its screen pages have an error" };
  if (dev.display.enabled && !dev.display.active) return { cls: "attn", text: "Needs attention: Homespeak isn't running its screen" };
  const links = [];
  if (dev.voice.enabled) links.push(!!dev.voice.connected);
  if (dev.display.enabled) links.push(!!dev.display.online);
  if (!links.length) return { cls: "", text: "Nothing turned on" };
  if (dev.voice.enabled && (dev.voice.links?.takeovers || dev.voice.links?.held_back)) {
    return { cls: "attn", text: "Needs attention: another connection is using its voice link" };
  }
  // test mode (D155): local speech only for a while, said wherever the voice is online
  const test = dev.voice.enabled && dev.voice.connected && (Number(dev.voice.test_mode_until) || 0) * 1000 > Date.now()
    ? " · test mode (local speech)" : "";
  if (links.every(Boolean)) return { cls: "ok", text: (dev.voice.busy ? "Talking now" : "Online") + test };
  if (links.some(Boolean)) {
    return { cls: "attn", text: dev.voice.enabled && !dev.voice.connected ? "Screen online, voice offline" : "Voice online, screen offline" + test };
  }
  return { cls: "off", text: "Offline" };
}

// The device's health from its hello (`diag`, voice protocol 1.3: the Satellite1), in words; null when it sent none.
// Said as it was when the device last connected.
function kib(n) {
  return n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.round(n / 1024)} kB`;
}
function duration(s) {
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  if (s < 172800) return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
  return `${Math.round(s / 86400)} days`;
}
const RESETS = {
  power_on: "power on", software: "restarted by its firmware", panic: "crashed", task_watchdog: "watchdog",
  interrupt_watchdog: "watchdog", watchdog: "watchdog", brownout: "power dipped (brownout)", external: "reset pin",
};
export function healthText(d) {
  if (!d || typeof d !== "object" || !Object.keys(d).some((k) => k !== "at")) return null;
  const parts = [];
  if (Number.isFinite(d.rssi)) {
    const q = d.rssi >= -60 ? "good" : d.rssi >= -70 ? "fair" : "weak";
    const ap = [d.bssid ? `access point ${d.bssid}` : "", d.channel ? `channel ${d.channel}` : ""].filter(Boolean).join(", ");
    parts.push(`Wi-Fi ${d.rssi} dBm (${q})${ap ? `, ${ap}` : ""}`);
  }
  if (Number.isFinite(d.uptime_s)) parts.push(`up ${duration(d.uptime_s)}`);
  if (d.reset) parts.push(`last start: ${RESETS[d.reset] || d.reset.replace(/_/g, " ")}`);
  if (Number.isFinite(d.wifi_drops) && d.wifi_drops > 0) parts.push(`Wi-Fi lost ${d.wifi_drops}× since it started`);
  if (Number.isFinite(d.links) && d.links > 1) parts.push(`reconnected to Homespeak ${d.links - 1}×`);
  if (Number.isFinite(d.heap_free)) {
    parts.push(`memory ${kib(d.heap_free)} free${Number.isFinite(d.heap_min) ? ` (lowest ${kib(d.heap_min)})` : ""}` +
      (Number.isFinite(d.psram_free) ? `, PSRAM ${kib(d.psram_free)}` : ""));
  }
  if (d.drop && typeof d.drop.why === "string") {
    parts.push(`last link ended${d.drop.during ? ` during ${d.drop.during.replace(/,/g, ", ")}` : ""}: ${d.drop.why}` +
      (Number.isFinite(d.drop.heap_free) ? ` (memory ${kib(d.drop.heap_free)} free)` : ""));
  }
  const weak = (Number.isFinite(d.rssi) && d.rssi < -70) || ["panic", "task_watchdog", "interrupt_watchdog", "watchdog", "brownout"].includes(d.reset);
  return { cls: weak ? "attn" : "", text: parts.join(" · ") };
}

// Link takeovers and reconnects held back (#24, voice/devices/links.py), in words; null when there were none in the
// last hour. A takeover from another address is a second device with this device's token, or someone else holding it.
export function linkText(l) {
  if (!l || typeof l !== "object" || !(l.takeovers > 0 || l.held_back > 0)) return null;
  const parts = [];
  if (l.takeovers > 0) {
    parts.push(`In the last hour a connection from another address took its voice link ${l.takeovers}×` +
      (l.last_from ? ` (last from ${l.last_from}${l.last_was ? `, taking it from ${l.last_was}` : ""})` : ""));
  }
  if (l.held_back > 0) parts.push(`${l.held_back} reconnect${l.held_back === 1 ? "" : "s"} held back for coming too fast`);
  return { cls: "attn", text: parts.join(" · "),
           hint: "Two devices with one token take the link from each other. Remove the one that shouldn't have it, or " +
                 "remove this device and pair it again for a new token." };
}

// The device's firmware against the newest release for its board (core/firmware.py), in words; null when there
// is nothing to say. Read-only: updating from Homespeak is step 3 of docs/plans/firmware-updates.md.
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
function shortDate(iso) {
  const d = new Date(iso || "");
  return Number.isNaN(d.getTime()) ? "" : `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}`;
}

export function firmwareText(fw) {
  if (!fw || !fw.running || fw.state === "unknown") return null;
  const newest = fw.newest ? `${fw.newest.version}${shortDate(fw.newest.built_at) ? ` (${shortDate(fw.newest.built_at)})` : ""}` : "";
  const seen = !fw.live && fw.seen_at ? ` (last seen ${shortDate(new Date(fw.seen_at * 1000).toISOString())})` : "";
  const running = `${fw.running}${seen}`;
  switch (fw.state) {
    case "up_to_date":
      return { cls: "ok", text: `${running} · up to date`, update: false };
    case "update_available": {
      const behind = fw.behind ? `, ${fw.behind} commit${fw.behind === 1 ? "" : "s"} newer`
        : fw.behind_builds ? `, ${fw.behind_builds} release${fw.behind_builds === 1 ? "" : "s"} newer` : "";
      return { cls: "attn", text: `${running} · newer firmware: ${newest}${behind}`, update: true };
    }
    case "local_build":
      return { cls: "", text: `${running} · not a release build; the newest release is ${newest}`, update: false };
    case "no_release":
      return { cls: "", text: `${running} · no release for this board yet`, update: false };
    default:
      return { cls: "", text: running, update: false };
  }
}

// A firmware update in words (core/firmware_updates.py job states).
export function jobText(job) {
  if (!job) return "";
  const v = job.version;
  switch (job.state) {
    case "waiting": return `Waiting to update to ${v}${job.blocker ? `: ${job.blocker}` : ""}`;
    case "offered": return `Offered ${v} to the device…`;
    case "downloading": return `Downloading ${v}: ${job.pct || 0}%`;
    case "restarting": return `${v} written and checked; restarting`;
    case "trial": return `Running ${v} on trial: it confirms after a minute healthy`;
    case "confirmed": return `Updated to ${v}`;
    case "rolled_back": return `${v} didn't confirm, so it went back to ${job.from || "the old version"}`;
    case "expired": return `The update to ${v} expired: ${job.note || "approve it again"}`;
    case "cancelled": return `The update to ${v} was stopped${job.note ? `: ${job.note}` : ""}`;
    case "failed": return `The update to ${v} failed: ${job.note || "unknown"}`;
    default: return "";
  }
}
const JOB_ACTIVE = ["waiting", "offered", "downloading", "restarting", "trial"];

// The Firmware fact: where it stands, the device's update settings, and (when it can) the Update button. Updates are
// off per device until turned on (nothing updates a device with them off), and every update is approved here by
// someone signed in, or by a whole-API token through the same two calls (D133).
export function firmwareBox({ h, api, toast, ask, dev }) {
  const box = h("div", {});
  let fw = dev.firmware;
  let settings = { ...(dev.firmware_settings || { updates: false }) };
  let timer = null;
  const name = dev.id;
  const refresh = async () => {
    try {
      const res = await api("GET", `api/devices/${encodeURIComponent(name)}`);
      fw = res.device.firmware;
      settings = { ...(res.device.firmware_settings || settings) };
      draw();
    } catch {
      // Keep what we had, and try again: one failed request mustn't stop the progress line.
      clearTimeout(timer);
      if (box.isConnected) timer = setTimeout(() => { if (box.isConnected) refresh(); }, 3000);
    }
  };
  const saveSettings = async (change) => {
    try {
      await api("PUT", "api/firmware/settings", { device: name, ...change });
      settings = { ...settings, ...change };
      toast(change.updates ? `Updates from Homespeak are on for ${name}.` : `Updates from Homespeak are off for ${name}.`);
    } catch (e) { toast(e.message || String(e)); }
    draw();
  };
  const update = async () => {
    const v = fw.newest.version;
    const items = [`From ${fw.running} to ${v}.`, "It waits for a quiet moment: no voice turn, doorbell, timer or sleep sound.",
      "The device checks the release's signature and the image before it restarts, and goes back to the old version if the new one doesn't confirm."];
    if (!await ask({ title: `Update ${dev.name || name}?`, items, ok: "Update" })) return;
    try {
      await api("POST", "api/firmware/update", { device: name, version: v });
      toast(`Update to ${v} approved.`);
    } catch (e) { toast(e.message || String(e)); }
    refresh();
  };
  const stop = async (job) => {
    try { await api("POST", `api/firmware/jobs/${encodeURIComponent(job.id)}/cancel`, {}); } catch (e) { toast(e.message || String(e)); }
    refresh();
  };
  function draw() {
    const t = firmwareText(fw);
    const job = fw?.job;
    const active = job && JOB_ACTIVE.includes(job.state);
    const canUpdate = t?.update && settings.updates && fw.live && !active;
    // replaceChildren prints a null or false argument as text ("null"), so only the rows that are there go in.
    box.replaceChildren(...[
      h("div", {}, t ? t.text : ""),
      job ? h("div", { class: active ? "" : "hint", role: "status" }, jobText(job),
        active && ["waiting", "offered", "downloading"].includes(job.state)
          ? [" ", h("button", { type: "button", class: "linkish", onclick: () => stop(job) }, "Stop")] : null) : null,
      canUpdate ? h("div", {}, h("button", { type: "button", class: "primary", onclick: update }, `Update to ${fw.newest.version}`)) : null,
      t?.update && !settings.updates ? h("div", { class: "hint" }, "Updates from Homespeak are off for this device.") : null,
      h("div", { class: "fw-settings" },
        toggleSwitch({ h, checked: settings.updates, label: "Updates from Homespeak", id: `fw-updates-${name}`,
          onchange: (e) => saveSettings({ updates: e.target.checked }) })),
    ].filter(Boolean));
    clearTimeout(timer);
    // Scheduled even before the box is on the page (the first draw runs before it is mounted); a box that is
    // gone by then stops polling.
    if (active) timer = setTimeout(() => { if (box.isConnected) refresh(); }, 3000);
  }
  draw();
  return box;
}

// The capabilities an owner can switch off on a device (D124), each enforced where it acts: the voice engine stops
// registering the music player and the music tool won't pick it; alerts stop going to its ring.
export const OFF_SWITCHES = [
  ["media", "Plays music", "Off: Homespeak never plays music here, and asks for another speaker."],
  ["notices", "Alerts on its light ring", "Off: urgent alerts and the doorbell don't light its ring."],
];

export function whatItDoes(dev) {
  if (dev.voice.enabled && dev.display.enabled) return "Voice and screen";
  if (dev.voice.enabled) return "Voice";
  if (dev.display.enabled) return "Screen";
  return "Nothing turned on";
}

export function agentLabel(name) {
  const n = String(name || "");
  return n ? n[0].toUpperCase() + n.slice(1) : "";
}

const GLYPHS = {
  voice: "M7 10h2v4H7zm4-3h2v10h-2zm4 2h2v6h-2z",
  screen: "M3 5h18v12H3zm2 2v8h14V7zM9 19h6v2H9z",
  both: "M2 5h14v10H2zm2 2v6h10V7zM18 7h1.5v6H18zm2.5-2H22v10h-1.5z",
};

export function deviceGlyph(dev) {
  const kind = dev.voice.enabled && dev.display.enabled ? "both" : dev.display.enabled ? "screen" : "voice";
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "20");
  svg.setAttribute("height", "20");
  svg.setAttribute("fill", "currentColor");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", GLYPHS[kind]);
  svg.append(path);
  return svg;
}

// ------------------------------------------------------------------ Add Device Modal
function openAddDeviceDialog({ h, api, toast, areasInfo, agents, defaultAgent, onCreated }) {
  const dlg = document.getElementById("dialog");
  let name = "";
  let devId = "";
  let idTouched = false;
  let area = "";
  let voiceOn = true;
  let voiceId = "";
  let voiceIdTouched = false;
  let agent = "";
  let displayOn = false;
  let screenId = "";
  let screenIdTouched = false;
  let board = "sunton-4.3";

  const errEl = h("p", { class: "signin-err", role: "alert", hidden: true });
  const idInp = h("input", {
    id: "add-dev-id",
    value: devId,
    required: true,
    pattern: "[a-z0-9][a-z0-9_\\-]{0,63}",
    placeholder: "dev-bench-assistant",
    spellcheck: "false",
    oninput: (e) => {
      idTouched = true;
      devId = e.target.value.trim();
      if (!voiceIdTouched) { voiceId = devId; voiceIdInp.value = voiceId; }
      if (!screenIdTouched) { screenId = devId; screenIdInp.value = screenId; }
    },
  });
  const nameInp = h("input", {
    id: "add-dev-name",
    value: name,
    required: true,
    placeholder: "Dev Bench Assistant",
    oninput: (e) => {
      name = e.target.value;
      if (!idTouched) {
        devId = slugify(name);
        idInp.value = devId;
        if (!voiceIdTouched) { voiceId = devId; voiceIdInp.value = voiceId; }
        if (!screenIdTouched) { screenId = devId; screenIdInp.value = screenId; }
      }
    },
  });
  const voiceIdInp = h("input", {
    value: voiceId,
    placeholder: "same as device id",
    spellcheck: "false",
    oninput: (e) => { voiceIdTouched = true; voiceId = e.target.value.trim(); },
  });
  const agentSel = h(
    "select",
    { onchange: (e) => { agent = e.target.value; } },
    h("option", { value: "" }, `Default (${defaultAgent})`),
    ...agents.map((a) => h("option", { value: a }, a)),
  );
  const voiceFields = h(
    "div",
    { class: "modal-subfields" },
    h("div", { class: "row" },
      h("div", {}, h("label", {}, "Voice satellite ID"), voiceIdInp),
      h("div", {}, h("label", {}, "Agent"), agentSel)),
  );

  const screenIdInp = h("input", {
    value: screenId,
    placeholder: "same as device id",
    spellcheck: "false",
    oninput: (e) => { screenIdTouched = true; screenId = e.target.value.trim(); },
  });
  const boardSel = h(
    "select",
    { onchange: (e) => { board = e.target.value; } },
    ...BOARDS.map((b) => h("option", { value: b.id, selected: b.id === board }, b.label)),
  );
  const displayFields = h(
    "div",
    { class: "modal-subfields", hidden: !displayOn },
    h("div", { class: "row" },
      h("div", {}, h("label", {}, "Screen ID"), screenIdInp),
      h("div", {}, h("label", {}, "Board type"), boardSel)),
  );

  const submitBtn = h("button", { class: "primary", type: "submit" }, "Create device");

  const form = h(
    "form",
    {
      class: "device-modal-form",
      novalidate: true,
      onsubmit: async (e) => {
        e.preventDefault();
        const trimmedName = name.trim();
        const finalId = (devId || slugify(trimmedName)).trim();
        if (!trimmedName) {
          errEl.textContent = "Enter a display name for this device.";
          errEl.hidden = false;
          nameInp.focus();
          return;
        }
        if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(finalId)) {
          errEl.textContent = "Device ID must use lowercase letters, digits, - and _ (up to 64 chars).";
          errEl.hidden = false;
          idInp.focus();
          return;
        }
        errEl.hidden = true;
        submitBtn.disabled = true;
        try {
          const payload = {
            id: finalId,
            name: trimmedName,
            area: area.trim(),
            voice: voiceOn ? { enabled: true, id: voiceId || finalId, agent } : { enabled: false },
            display: displayOn
              ? { enabled: true, screen_id: screenId || finalId, board }
              : { enabled: false },
          };
          const res = await api("POST", "api/devices", payload);
          dlg.close();
          const note = saveSummary(res);
          toast(note.text, note.bad);
          onCreated(res.id || finalId);
        } catch (ex) {
          errEl.textContent = ex.message;
          errEl.hidden = false;
        } finally {
          submitBtn.disabled = false;
        }
      },
    },
    h("h2", {}, "Add device"),
    h("p", { class: "hint" }, "A logical device can have Voice, a Display, or both."),
    h("label", { for: "add-dev-name" }, "Display name"),
    nameInp,
    h("label", { for: "add-dev-id" }, "Device ID"),
    idInp,
    h("label", {}, "Area"),
    renderAreaControl({ h, value: area, areasInfo, onChange: (v) => { area = v; } }),
    h("div", { class: "modal-cap-group" },
      h("label", { class: "check" },
        h("input", {
          type: "checkbox",
          checked: voiceOn,
          onchange: (e) => { voiceOn = e.target.checked; voiceFields.hidden = !voiceOn; },
        }),
        h("strong", {}, "Voice"),
        h("span", { class: "hint inline-hint" }, "Satellite microphone, speaker & agent"),
      ),
      voiceFields,
      h("label", { class: "check" },
        h("input", {
          type: "checkbox",
          checked: displayOn,
          onchange: (e) => { displayOn = e.target.checked; displayFields.hidden = !displayOn; },
        }),
        h("strong", {}, "Display"),
        h("span", { class: "hint inline-hint" }, "Touchscreen panel & Screen Designer"),
      ),
      displayFields,
    ),
    errEl,
    h("div", { class: "actions end" },
      h("button", { type: "button", onclick: () => dlg.close() }, "Cancel"),
      submitBtn,
    ),
  );

  dlg.classList.add("dialog-wide");
  dlg.replaceChildren(form);
  dlg.onclose = () => dlg.classList.remove("dialog-wide");
  dlg.onclick = (e) => { if (e.target === dlg) dlg.close(); };
  dlg.showModal();
  nameInp.focus();
}

// ------------------------------------------------------------------ Devices List Page
export async function mountDevicesList({ h, api, toast, ask, main, navigate }) {
  const root = h("div", { class: "devices-list-root" });
  main.replaceChildren(root);
  root.replaceChildren(h("p", { class: "muted" }, "Loading devices…"));
  const [data, areasInfo] = await Promise.all([
    api("GET", "api/devices"),
    api("GET", "api/ha/areas").catch(() => ({ ok: false, online: false, source: "none", areas: [] })),
  ]);
  if (!root.isConnected) return null;

  const devices = data.logical_devices || [];
  const voiceEngine = data.voice;

  const rows = [...devices]
    .sort((x, y) => (x.name || x.id).localeCompare(y.name || y.id, undefined, { sensitivity: "base" }))
    .map((dev) => {
      const st = deviceStatus(dev);
      const sub = [dev.area, whatItDoes(dev),
        dev.voice.enabled ? `answers as ${agentLabel(dev.voice.effective_agent || data.default_agent)}` : "",
        firmwareText(dev.firmware)?.update ? "newer firmware available" : ""].filter(Boolean);
      return h(
        "a",
        {
          class: "dev-row",
          href: `#devices/${encodeURIComponent(dev.id)}`,
          onclick: (e) => {
            e.preventDefault();
            navigate(`#devices/${encodeURIComponent(dev.id)}`);
          },
        },
        h("span", { class: "dev-glyph", "aria-hidden": "true" }, deviceGlyph(dev)),
        h("span", { class: "dev-text" },
          h("span", { class: "dev-name" }, dev.name || dev.id),
          h("span", { class: "dev-sub" }, sub.join(" · "))),
        h("span", { class: `status ${st.cls}` }, st.text),
        h("span", { class: "chev", "aria-hidden": "true" }),
      );
    });

  // Engines: nothing while they answer; a banner when one doesn't (the Settings page has the details).
  const problems = [];
  if (!voiceEngine) {
    problems.push(["The voice engine isn't answering.", "Devices can't listen or talk until it's back. Homespeak keeps trying."]);
  } else if (!voiceEngine.ha) {
    problems.push(["Home Assistant isn't connected.", "The assistant can't see or switch anything in the house until it's back."]);
  }
  if (!data.screens_engine && devices.some((d) => d.display.enabled)) {
    problems.push(["The screen engine isn't answering.", "Screens keep their last page. Homespeak keeps trying."]);
  }

  root.replaceChildren(
    h(
      "div",
      { class: "page-head" },
      h("div", {},
        h("h2", { class: "page-title" }, "Devices"),
        h("p", { class: "muted" }, "Nightstands, speakers and screens in your home."),
      ),
      h(
        "button",
        {
          type: "button",
          onclick: () => openAddDeviceDialog({
            h,
            api,
            toast,
            areasInfo,
            agents: data.agents || [],
            defaultAgent: data.default_agent || "default",
            onCreated: (newId) => navigate(`#devices/${encodeURIComponent(newId)}`),
          }),
        },
        "Add a device by hand",
      ),
    ),
    pairingPanel({
      h, api, toast, ask, devices, areasInfo, renderAreaControl,
      onChanged: () => mountDevicesList({ h, api, toast, ask, main, navigate }),
    }),
    ...problems.map(([title, text]) => h("div", { class: "banner problem", role: "status" },
      h("div", { class: "grow" }, h("strong", {}, title), " ", h("span", { class: "hint" }, text)))),
    devices.length
      ? h("div", { class: "dev-list" }, ...rows)
      : h("div", { class: "panel" }, h("p", { class: "muted" },
          "No devices yet. A nightstand asks to join by itself when it's switched on; it shows up here to approve.")),
  );
  return null;
}

// ------------------------------------------------------------------ Full-Page Device Editor
// Unsaved edits, per device, kept while moving between the device page and its screen pages (#devices/<id>/screen):
// both edit one draft and one Save writes it. Dropped on Save and Discard.
const unsavedDrafts = new Map();

export function deviceHash(id, view = "") {
  return `#devices/${encodeURIComponent(id)}${view ? `/${view}` : ""}`;
}

export async function mountDeviceEditor({ h, api, toast, ask, main, navigate, deviceId, loadHistory, view = "" }) {
  const root = h("div", { class: "device-editor-root" });
  main.replaceChildren(root);
  root.replaceChildren(h("p", { class: "muted" }, "Loading device…"));

  const [detail, areasInfo, entitiesInfo] = await Promise.all([
    api("GET", `api/devices/${encodeURIComponent(deviceId)}`),
    api("GET", "api/ha/areas").catch(() => ({ ok: false, online: false, source: "none", areas: [] })),
    api("GET", "api/ha/entities").catch(() => ({ ok: false, online: false, source: "none", entities: [] })),
  ]);
  if (!root.isConnected) return null;

  const dev = detail.device;
  if (dev.id && dev.id !== deviceId && typeof history !== "undefined" && typeof history.replaceState === "function") {
    history.replaceState(null, "", deviceHash(dev.id, view));
  }
  const agents = detail.agents || [];
  const defaultAgent = detail.default_agent || "default";
  const wakeOpts = detail.wake_sounds || { sounds: [{ id: "soft", label: "Soft" }, { id: "bell", label: "Bell" }, { id: "low", label: "Low" }], default: { sound: "soft", volume: 5, night_volume: 2 }, max_volume: 8, night: { start: "21:00", end: "07:00" } };
  const haEntities = entitiesInfo.entities || [];

  // Mutable draft state for this full-page editor.
  // Never replace an existing errored screen YAML with a blank starter doc.
  const draft = {
    name: dev.name || dev.id,
    area: dev.area || "",
    note: dev.note || "",
    off: Array.isArray(dev.off) ? [...dev.off] : [],
    voice: {
      enabled: !!dev.voice.enabled,
      id: dev.voice.id || dev.id,
      agent: dev.voice.agent || "",
      wake_sound: { ...wakeOpts.default, ...(dev.voice.wake_sound || {}) },
      wake_priority: Number(dev.voice.wake_priority) || 0,
    },
    display: {
      enabled: !!dev.display.enabled,
      screen_id: dev.display.screen_id || dev.display.disabled_screen || dev.id,
      doc: dev.display.doc
        ? JSON.parse(JSON.stringify(dev.display.doc))
        : (dev.display.enabled && !dev.display.error && !dev.display.has_config
            ? blankScreenDoc(dev.display.screen_id || dev.id, dev.voice.enabled ? (dev.voice.id || dev.id) : "", dev.display.board || "sunton-4.3")
            : null),
    },
  };

  let dirty = false;
  const kept = unsavedDrafts.get(dev.id);
  if (kept) {
    Object.assign(draft, kept);
    dirty = true;
  }
  // Save sits in the page header (and, on a phone, at the end of the page): enabled, with "Unsaved changes" beside
  // it, once something changed. Nothing floats over the page.
  const controls = saveControls({
    h,
    onSave: () => doSave(),
    onDiscard: () => {
      dirty = false;
      unsavedDrafts.delete(dev.id);
      setUnsaved(`device:${dev.id}`, false);
      if (designer) { designer.destroy(); designer = null; }
      mountDeviceEditor({ h, api, toast, ask, main, navigate, deviceId: dev.id, loadHistory, view });
    },
  });
  controls.set(dirty);
  let saving = false;
  let designer = null;
  let designerError = "";
  let displayLoadError = dev.display.error || "";
  let topicAutoSync = !dev.display.has_config && (!draft.display.doc || !draft.display.doc.topic || draft.display.doc.topic === draft.display.screen_id);
  const brightnessErrors = { screen_brightness: "", sleep_brightness: "" };
  const brightnessListId = `hs-bri-ent-${Math.random().toString(36).slice(2, 8)}`;

  function firstFormError() {
    if (!draft.display.enabled) return "";
    if (brightnessErrors.screen_brightness) return brightnessErrors.screen_brightness;
    if (brightnessErrors.sleep_brightness) return brightnessErrors.sleep_brightness;
    if (designerError) return designerError;
    return "";
  }

  function markDirty() {
    dirty = true;
    unsavedDrafts.set(dev.id, draft);
    setUnsaved(`device:${dev.id}`, true);
    controls.set(true);
  }

  function buildPayload() {
    const payload = {
      name: draft.name.trim(),
      area: draft.area.trim(),
      note: draft.note.trim(),
      off: [...draft.off],
      voice: draft.voice.enabled
        ? { enabled: true, id: draft.voice.id.trim() || dev.id, agent: draft.voice.agent, wake_sound: { ...draft.voice.wake_sound }, wake_priority: draft.voice.wake_priority }
        : { enabled: false },
      display: draft.display.enabled
        ? {
            enabled: true,
            screen_id: draft.display.screen_id.trim() || dev.id,
            ...(draft.display.doc ? { doc: draft.display.doc } : {}),
          }
        : { enabled: false },
    };
    return payload;
  }

  async function ensureDisplayDoc() {
    if (draft.display.doc) return;
    const sid = draft.display.screen_id || dev.id;
    try {
      const loaded = await api("GET", `api/screens/${encodeURIComponent(sid)}`);
      displayLoadError = "";
      draft.display.doc = loaded.screen;
    } catch (ex) {
      if (ex?.status === 404 || /^no screen\b/i.test(ex?.message || "")) {
        displayLoadError = "";
        draft.display.doc = blankScreenDoc(sid, draft.voice.enabled ? draft.voice.id : "", dev.display.board || "sunton-4.3");
      } else {
        displayLoadError = ex?.message || "Could not load screen config.";
        draft.display.doc = null;
      }
    }
  }

  async function doSave() {
    const err = firstFormError();
    if (err) { toast(err, true); return; }
    if (saving) return;
    saving = true;
    controls.busy(true);
    try {
      const res = await api("PUT", `api/devices/${encodeURIComponent(dev.id)}`, buildPayload());
      dirty = false;
      unsavedDrafts.delete(dev.id);
      setUnsaved(`device:${dev.id}`, false);
      controls.set(false);
      const note = saveSummary(res);
      toast(note.text, note.bad);
      if (designer) { designer.destroy(); designer = null; }
      navigate(deviceHash(dev.id, view));
    } catch (ex) {
      toast(ex.message, true);
    } finally {
      saving = false;
      controls.busy(false);
    }
  }

  async function doDelete() {
    const ownedScreenId = (dev.display.enabled && dev.display.has_config)
      ? dev.display.screen_id
      : (dev.display.has_saved_config ? dev.display.disabled_screen : "");
    const extra = ownedScreenId
      ? ` Its display config (screens/${ownedScreenId}.yaml) will also be removed and kept in history.`
      : " Its history stays, so it can be restored.";
    if (!await ask({
      title: `Remove ${draft.name || dev.id}?`,
      text: `Remove this device from Homespeak?${extra}`,
      ok: "Remove device",
      danger: true,
    })) return;
    try {
      const res = await api("DELETE", `api/devices/${encodeURIComponent(dev.id)}`);
      unsavedDrafts.delete(dev.id);
      setUnsaved(`device:${dev.id}`, false);
      const note = saveSummary(res);
      toast(note.text, note.bad);
      if (designer) designer.destroy();
      navigate("#devices");
    } catch (ex) {
      toast(ex.message, true);
    }
  }

  function renderHeader() {
    const st = deviceStatus(dev);
    return h(
      "div",
      { class: "editor-head" },
      h(
        "a",
        {
          href: "#devices",
          class: "back-link",
          onclick: (e) => {
            e.preventDefault();
            navigate("#devices");
          },
        },
        "Devices",
      ),
      h("div", { class: "editor-head-row" },
        h("div", { class: "editor-title-row" },
          h("span", { class: "dev-glyph", "aria-hidden": "true" }, deviceGlyph(dev)),
          h("div", {},
            h("h2", { class: "page-title", "data-header-title": "1" }, draft.name || dev.id),
            h("span", { class: `status ${st.cls}` }, st.text))),
        controls.render()),
    );
  }

  // The same controls again at the end of the page, for a phone (CSS shows this copy only on narrow screens).
  function renderEndSave() {
    return h("div", { class: "save-end" }, controls.render());
  }

  function help(text) {
    return h("p", { class: "hint" }, text);
  }

  function renderGeneralSection() {
    return h(
      "section",
      { class: "panel editor-section" },
      h("h2", {}, "General"),
      h(
        "div",
        { class: "row" },
        h(
          "div",
          {},
          h("label", { for: "dev-name" }, "Name"),
          h("input", {
            id: "dev-name",
            value: draft.name,
            placeholder: dev.id,
            oninput: (e) => {
              draft.name = e.target.value;
              const titleEl = root.querySelector("[data-header-title]");
              if (titleEl) titleEl.textContent = draft.name || dev.id;
              markDirty();
            },
          }),
          help("What you call it in Homespeak."),
        ),
        h(
          "div",
          {},
          h("label", { for: "dev-area" }, "Room"),
          renderAreaControl({
            h,
            id: "dev-area",
            value: draft.area,
            areasInfo,
            onChange: (v) => {
              draft.area = v;
              markDirty();
            },
          }),
          help("From your Home Assistant areas. The assistant uses it, so \"the lights\" means this room's lights."),
        ),
      ),
      h("label", { for: "dev-note" }, "Notes"),
      h("input", {
        id: "dev-note",
        value: draft.note,
        placeholder: "Where it is, what's inside it",
        oninput: (e) => {
          draft.note = e.target.value;
          markDirty();
        },
      }),
    );
  }

  function renderVoiceSection() {
    const toggle = toggleSwitch({
      h,
      id: "toggle-voice",
      checked: draft.voice.enabled,
      label: "",
      ariaLabel: "Voice",
      onchange: (e) => {
        draft.voice.enabled = e.target.checked;
        if (draft.voice.enabled && !draft.voice.id) draft.voice.id = dev.id;
        markDirty();
        draw();
      },
    });

    if (!draft.voice.enabled) {
      return h(
        "section",
        { class: "panel editor-section" },
        h("div", { class: "section-header-row" }, h("h2", {}, "Voice"), toggle),
        help("Voice is off. Turn it on if this device has a microphone and speaker."),
      );
    }

    return h(
      "section",
      { class: "panel editor-section" },
      h("div", { class: "section-header-row" }, h("h2", {}, "Voice"), toggle),
      help("Listens for the wake word and answers out loud."),
      h("label", { for: "voice-agent" }, "Assistant"),
      h(
        "select",
        {
          id: "voice-agent",
          class: "field-narrow",
          onchange: (e) => {
            draft.voice.agent = e.target.value;
            markDirty();
          },
        },
        h("option", { value: "", selected: !draft.voice.agent }, `${agentLabel(defaultAgent)} (the household default)`),
        ...agents.map((a) => h("option", { value: a, selected: a === draft.voice.agent }, agentLabel(a))),
      ),
      help("Who answers on this device: their voice and personality. A change applies from the next question."),
      // the chime plays from the device's own speaker: none, no chime to choose (#159)
      capShown(dev, "speaker") ? renderWakeSound() : null,
      renderWakePriority(),
      renderSwitches(),
      h(
        "details",
        { class: "advanced-box" },
        h("summary", {}, "Advanced"),
        h("label", { for: "voice-id" }, "Voice link name"),
        h("input", {
          id: "voice-id",
          class: "field-narrow",
          value: draft.voice.id,
          spellcheck: "false",
          placeholder: dev.id,
          oninput: (e) => {
            draft.voice.id = e.target.value.trim();
            if (draft.display.doc) draft.display.doc.paired_voice = draft.voice.id;
            markDirty();
          },
        }),
        help("Only for a device set up by hand with a typed-in token: the name it connects with. A paired device uses its device ID and never needs this."),
      ),
    );
  }

  // What the owner may switch off on this device (`off:` in devices.yaml, D124 and D41's per-device list). Only what
  // it can do (or might: not confirmed yet) is offered; what it can't is hidden, like every other option.
  function renderSwitches() {
    const offered = OFF_SWITCHES.filter(([name]) => {
      const e = can(dev, name);
      return e.state !== "no" || e.why === "off";
    });
    if (!offered.length) return null;
    return h("fieldset", { class: "switches" },
      h("legend", {}, "On this device"),
      ...offered.map(([name, label, hint]) => h("div", {},
        h("label", { class: "check" },
          h("input", {
            type: "checkbox",
            checked: !draft.off.includes(name),
            onchange: (e) => {
              draft.off = e.target.checked ? draft.off.filter((n) => n !== name) : [...new Set([...draft.off, name])];
              markDirty();
            },
          }),
          label),
        help(hint),
        unconfirmedNote({ h, dev, name }))));
  }

  // Which device answers when several hear the same wake word (wake_priority in devices.yaml, #83).
  function renderWakePriority() {
    const p = draft.voice.wake_priority;
    const choice = p > 0 ? "1" : p < 0 ? "-1" : "0";
    return h(
      "div",
      {},
      h("label", { for: "wake-priority" }, "When other devices hear it too"),
      h("div", { class: "field-narrow" },
        h("select",
          { id: "wake-priority", onchange: (e) => { draft.voice.wake_priority = Number(e.target.value); markDirty(); } },
          h("option", { value: "1", selected: choice === "1" }, "This device answers"),
          h("option", { value: "0", selected: choice === "0" }, "The one that heard it best answers"),
          h("option", { value: "-1", selected: choice === "-1" }, "Let the others answer"))),
      help("If two devices hear the same wake word, only one answers. Pick “This device answers” for the room's main speaker."),
    );
  }

  // The chime the device plays itself the moment it accepts its wake word (voice/sounds/wake.py).
  function renderWakeSound() {
    const ws = draft.voice.wake_sound;
    const max = wakeOpts.max_volume || 8;
    const off = ws.sound === "off";
    const level = (v, zero) => (Number(v) ? `${v} of ${max}` : zero);
    const slider = (id, key, zero) => {
      const out = h("output", { for: id }, level(ws[key], zero));
      return h("div", { class: "range-row" },
        h("input", {
          id,
          type: "range",
          min: 0,
          max,
          step: 1,
          value: Number(ws[key]) || 0,
          disabled: off,
          oninput: (e) => { ws[key] = Number(e.target.value); out.textContent = level(ws[key], zero); markDirty(); },
        }),
        out);
    };
    const preview = () => {
      if (off) return;
      const vol = Number(ws.volume);
      if (!vol) return;
      const a = new Audio(`ui/wake/${encodeURIComponent(ws.sound)}.wav`);
      a.volume = Math.min(1, Math.pow(10, ((vol - max) * 4) / 20));   // the device's scale: 4 dB a step
      a.play().catch(() => {});
    };
    return h(
      "div",
      { class: "wake-sound" },
      h("label", { for: "wake-sound" }, "Wake chime"),
      h("div", { class: "wake-volume-row field-narrow" },
        h(
          "select",
          {
            id: "wake-sound",
            onchange: (e) => { ws.sound = e.target.value; markDirty(); draw(); },
          },
          h("option", { value: "off", selected: off }, "None"),
          ...(wakeOpts.sounds || []).map((o) => h("option", { value: o.id, selected: o.id === ws.sound }, o.label)),
        ),
        h("button", { type: "button", disabled: off, onclick: preview, title: "Play it here at this volume" }, "Play")),
      help("Plays on the device the moment it hears the wake word, so you know it's listening."),
      h("div", { class: "row" },
        h("div", {}, h("label", { for: "wake-volume" }, "Chime volume"), slider("wake-volume", "volume", "Off")),
        h("div", {}, h("label", { for: "wake-night-volume" }, "At night"), slider("wake-night-volume", "night_volume", "Silent"),
          h("p", { class: "hint" }, `Night is ${wakeOpts.night.start} to ${wakeOpts.night.end} (`,
            h("a", { href: "#settings" }, "change"), ")."))),
    );
  }

  function renderDisplaySection() {
    const toggle = toggleSwitch({
      h,
      id: "toggle-display",
      checked: draft.display.enabled,
      label: "",
      ariaLabel: "Screen",
      onchange: async (e) => {
        draft.display.enabled = e.target.checked;
        if (draft.display.enabled) {
          await ensureDisplayDoc();
        } else {
          brightnessErrors.screen_brightness = "";
          brightnessErrors.sleep_brightness = "";
          designerError = "";
          if (designer) {
            designer.destroy();
            designer = null;
          }
        }
        markDirty();
        draw();
      },
    });

    if (!draft.display.enabled) {
      const preserved = dev.display.has_saved_config || (dev.display.enabled && dev.display.has_config);
      return {
        section: h(
          "section",
          { class: "panel editor-section" },
          h("div", { class: "section-header-row" }, h("h2", {}, "Screen"), toggle),
          h(
            "p",
            { class: "hint" },
            preserved
              ? "The screen is off. Its pages are kept and come back when you turn it on again."
              : "No screen. Turn this on if the device has a touchscreen.",
          ),
        ),
        mountDesigner: null,
      };
    }

    if (displayLoadError && !draft.display.doc) {
      return {
        section: h(
          "section",
          { class: "panel editor-section" },
          h("div", { class: "section-header-row" }, h("h2", {}, "Screen"), toggle),
          h("p", { class: "signin-err", role: "alert" }, `Could not load screens/${draft.display.screen_id}.yaml: ${displayLoadError}`),
          h("p", { class: "hint" }, "Fix the file, or restore an earlier version from History below. Saving General or Voice here doesn't touch it."),
        ),
        mountDesigner: null,
      };
    }

    const sdoc = draft.display.doc;
    if (!sdoc) {
      return {
        section: h(
          "section",
          { class: "panel editor-section" },
          h("div", { class: "section-header-row" }, h("h2", {}, "Screen"), toggle),
          h("p", { class: "muted" }, "Loading display configuration…"),
        ),
        mountDesigner: null,
      };
    }
    const isP1 = (sdoc.protocol || "1.0") === "1.0";
    const savedScreen = !!(dev.display.enabled && dev.display.has_config);

    const briDatalist = h(
      "datalist",
      { id: brightnessListId },
      ...haEntities
        .filter((e) => ["input_number", "number", "sensor"].includes(e.domain))
        .map((e) => h("option", { value: e.entity_id }, e.name || e.entity_id)),
    );

    // Brightness: a slider while it is a fixed percentage; following a Home Assistant value or a schedule is one
    // link away (the full editor, shown at once when the value already is one of those).
    const brightness = (key, label, fallback) => {
      const value = sdoc[key] ?? fallback;
      const wrap = h("div", {});
      const advanced = () => wrap.replaceChildren(renderBrightnessEditor({
        h,
        label,
        value: sdoc[key] ?? fallback,
        entityListId: brightnessListId,
        onChange: (val, err) => {
          sdoc[key] = val;
          brightnessErrors[key] = err;
          markDirty();
          designer?.triggerPreview();
        },
      }));
      if (typeof value !== "number") {
        advanced();
        return wrap;
      }
      const out = h("output", {}, `${value}%`);
      wrap.replaceChildren(
        h("label", { for: `bri-${key}` }, label),
        h("div", { class: "range-row" },
          h("input", {
            id: `bri-${key}`, type: "range", min: 0, max: 100, step: 1, value,
            oninput: (e) => {
              sdoc[key] = Number(e.target.value);
              out.textContent = `${sdoc[key]}%`;
              markDirty();
              designer?.triggerPreview();
            },
          }),
          out),
      );
      return wrap;
    };
    const briBox = h("div", { class: "row" },
      brightness("screen_brightness", "Brightness", 100),
      brightness("sleep_brightness", "When dimmed", 10));
    const briMore = h("p", { class: "hint" },
      h("button", {
        type: "button",
        class: "linkish",
        onclick: () => {
          briBox.replaceChildren(...["screen_brightness", "sleep_brightness"].map((key) => renderBrightnessEditor({
            h,
            label: key === "screen_brightness" ? "Brightness" : "When dimmed",
            value: sdoc[key] ?? (key === "screen_brightness" ? 100 : 10),
            entityListId: brightnessListId,
            onChange: (val, err) => {
              sdoc[key] = val;
              brightnessErrors[key] = err;
              markDirty();
              designer?.triggerPreview();
            },
          })));
          briMore.remove();
        },
      }, "Follow a Home Assistant value or a schedule instead"));
    const briAllFixed = typeof (sdoc.screen_brightness ?? 100) === "number" && typeof (sdoc.sleep_brightness ?? 10) === "number";

    const DIM = [[10, "10 seconds"], [20, "20 seconds"], [30, "30 seconds"], [60, "1 minute"], [120, "2 minutes"],
                 [300, "5 minutes"], [0, "Never"]];
    const dimNow = num(sdoc.sleep_timeout, 20);
    const dimOpts = DIM.some(([v]) => v === dimNow) ? DIM : [...DIM, [dimNow, `${dimNow} seconds`]];

    // A fact with a Change link that turns it into its input (board, connection, time zone).
    const changeable = (label, text, input) => {
      const dd = h("dd", {}, text, " ",
        h("button", { type: "button", class: "linkish", onclick: () => dd.replaceChildren(input) }, "Change"));
      return [h("dt", {}, label), dd];
    };
    const boardName = (id) => (BOARDS.find((b) => b.id === id) || { label: id }).label;
    const reported = dev.display.reported_board && BOARDS.some((b) => b.id === dev.display.reported_board)
      ? dev.display.reported_board : "";
    const boardSel = h(
      "select",
      { id: "disp-board", onchange: (e) => { sdoc.board = e.target.value; markDirty(); designer?.triggerPreview(true); } },
      ...BOARDS.map((b) => h("option", { value: b.id, selected: (sdoc.board || "sunton-4.3") === b.id }, b.label)),
    );
    const protoSel = h(
      "select",
      { id: "disp-proto", onchange: (e) => { sdoc.protocol = e.target.value; markDirty(); draw(); } },
      h("option", { value: "2", selected: !isP1 }, "Homespeak link (protocol 2)"),
      h("option", { value: "1.0", selected: isP1 }, "MQTT (protocol 1.0, the older one)"),
    );
    const tzInput = h("input", {
      id: "disp-tz",
      value: sdoc.time_zone || "UTC",
      placeholder: "America/Los_Angeles",
      oninput: (e) => { sdoc.time_zone = e.target.value.trim(); markDirty(); designer?.triggerPreview(); },
    });
    const screenIdInput = h("input", {
      id: "disp-screen-id",
      value: draft.display.screen_id,
      spellcheck: "false",
      oninput: (e) => {
        draft.display.screen_id = e.target.value.trim();
        if (topicAutoSync) {
          sdoc.topic = draft.display.screen_id || dev.id;
          const topicInp = root.querySelector("#disp-topic");
          if (topicInp) topicInp.value = sdoc.topic;
        }
        markDirty();
      },
    });

    const advanced = h(
      "details",
      { class: "advanced-box" },
      h("summary", {}, "Advanced"),
      h("dl", { class: "facts" },
        ...changeable("Screen model",
          [boardName(sdoc.board || "sunton-4.3"),
           reported && reported === (sdoc.board || "sunton-4.3") ? h("span", { class: "hint" }, " · reported by the screen") : null,
           reported && reported !== (sdoc.board || "sunton-4.3")
             ? h("span", { class: "hint" }, ` · the screen says it is a ${boardName(reported)} `,
                 h("button", { type: "button", class: "linkish", onclick: () => { sdoc.board = reported; markDirty(); draw(); } }, "Use that"))
             : null],
          boardSel),
        ...changeable("Connection",
          isP1 ? "MQTT (protocol 1.0, the older one)" : "Homespeak link",
          protoSel),
        ...changeable("Time zone", sdoc.time_zone || "UTC", tzInput),
        h("dt", {}, "Screen ID"),
        h("dd", {}, savedScreen ? h("code", {}, draft.display.screen_id) : screenIdInput),
      ),
      isP1
        ? h("div", {},
            h("label", { for: "disp-topic" }, "MQTT name"),
            h("input", {
              id: "disp-topic",
              class: "field-narrow",
              value: sdoc.topic || draft.display.screen_id,
              spellcheck: "false",
              oninput: (e) => { topicAutoSync = false; sdoc.topic = e.target.value.trim(); markDirty(); },
            }),
            help("The panel name typed into this screen's setup page. Only MQTT screens use it."))
        : null,
      sdoc.enabled
        ? h("div", { class: "adv-switch" },
            toggleSwitch({
              h,
              id: "display-active",
              checked: true,
              label: "Homespeak runs this screen",
              onchange: (e) => { sdoc.enabled = e.target.checked; markDirty(); draw(); },
            }),
            help("Turn off only to hand the screen back to the old add-on."))
        : null,
    );

    const section = h(
      "section",
      { class: "panel editor-section display-panel" },
      briDatalist,
      h("div", { class: "section-header-row" }, h("h2", {}, "Screen"), toggle),
      sdoc.enabled
        ? null
        : h("div", { class: "banner" },
            h("div", { class: "grow" },
              h("strong", {}, "Homespeak isn't running this screen yet."),
              h("div", { class: "hint" }, "Something else (the old add-on) still drives it. Switch over once that's turned off for this screen.")),
            h("button", { type: "button", class: "primary", onclick: () => { sdoc.enabled = true; markDirty(); draw(); } }, "Switch to Homespeak")),
      briBox,
      // a backlight that only turns on and off (the CrowPanel 7.0): the levels still say on (above 0) or off
      can(dev, "screen.backlight").state === "no" && can(dev, "screen.backlight").why === "hardware"
        ? h("p", { class: "hint" }, "This screen's backlight only turns on or off: any level above 0 is on.") : null,
      briAllFixed ? briMore : null,
      h("label", { for: "disp-sleep" }, "Dim after"),
      h(
        "select",
        {
          id: "disp-sleep",
          class: "field-narrow",
          onchange: (e) => { sdoc.sleep_timeout = Number(e.target.value); markDirty(); designer?.triggerPreview(); },
        },
        ...dimOpts.map(([v, l]) => h("option", { value: v, selected: v === dimNow }, l)),
      ),
      help("With nobody touching it, the screen dims and shows the clock (or its first page)."),
      renderLayoutChoice(sdoc),
      renderAlertQuiet(sdoc),
      renderGreeting(sdoc),
      advanced,
      renderPagesTeaser(sdoc),
    );

    return { section, mountDesigner: null };
  }

  // Alert quiet hours (`alert_quiet`, D136): no banner on this screen between these times, house time, whoever sent
  // it (every screen, or this one by name), and a normal alert only as a chip (D141). Both empty: none. The same
  // time twice: all day.
  function renderAlertQuiet(sdoc) {
    const q = sdoc.alert_quiet || {};
    const set = (key, value) => {
      const now = sdoc.alert_quiet || {};
      const next = { start: now.start || "", end: now.end || "", [key]: value };
      if (!next.start && !next.end) delete sdoc.alert_quiet;
      else sdoc.alert_quiet = next;    // one end alone is refused by the save, with the reason
      markDirty();
    };
    const time = (key, label) => h("div", {},
      h("label", { for: `disp-alert-quiet-${key}` }, label),
      h("input", { id: `disp-alert-quiet-${key}`, type: "time", class: "field-narrow", value: q[key] || "",
                   onchange: (e) => set(key, e.target.value) }));
    return [
      h("div", { class: "row" }, time("start", "Quiet for alerts from"), time("end", "Until")),
      help("In these hours, in the house's time zone, banners from Home Assistant (a bird, a whale) don't show on this screen, whether they were sent to every screen or to this one, and a normal alert is only a chip, without taking over the screen. Urgent alerts still take over. Leave both empty for none; the same time in both is all day. A dark room never lights up for a banner."),
    ];
  }

  // The greeting (#20): "Good morning" as a banner when the room lights up or a tap wakes the screen. On unless the
  // screen file says `greeting: false`.
  function renderGreeting(sdoc) {
    return [
      toggleSwitch({ h, id: "disp-greeting", checked: sdoc.greeting !== false, label: "Greet when the room comes alive",
        onchange: (e) => { if (e.target.checked) delete sdoc.greeting; else sdoc.greeting = false; markDirty(); } }),
      help("\"Good morning\", \"Good afternoon\" or \"Good evening\" for a few seconds when the lights come on or a tap wakes the screen, once per part of the day and never at night. It is a banner, so the quiet hours above hold for it too."),
    ];
  }

  // Density and home layout (screen keys 5 and 6): only on a screen that takes them (caps `screen.layout`). One that
  // can't keeps a non-default setting, with a warning and Remove (D124).
  function renderLayoutChoice(sdoc) {
    const set = (sdoc.density || "comfortable") !== "comfortable" || (sdoc.home_layout || "classic") !== "classic";
    if (!capShown(dev, "screen.layout")) {
      return set ? keptNote({ h, dev, name: "screen.layout", what: "A density or home layout",
        instead: "draws the classic home at comfortable size",
        onRemove: () => { delete sdoc.density; delete sdoc.home_layout; markDirty(); draw(); designer?.triggerPreview(); } }) : null;
    }
    return [
      h("div", { class: "row" },
        h("div", {},
          h("label", { for: "disp-density" }, "Density"),
          h(
            "select",
            { id: "disp-density", onchange: (e) => { sdoc.density = e.target.value; markDirty(); designer?.triggerPreview(); } },
            ...[["comfortable", "Comfortable"], ["compact", "Compact"]].map(([v, l]) =>
              h("option", { value: v, selected: (sdoc.density || "comfortable") === v }, l)),
          )),
        h("div", {},
          h("label", { for: "disp-home-layout" }, "Home layout"),
          h(
            "select",
            { id: "disp-home-layout", onchange: (e) => { sdoc.home_layout = e.target.value; markDirty(); designer?.triggerPreview(); } },
            ...[["classic", "Classic"], ["split", "Split clock"]].map(([v, l]) =>
              h("option", { value: v, selected: (sdoc.home_layout || "classic") === v }, l)),
          ))),
      help("Comfortable keeps tiles the size they are on the 4.3\" screen; compact fits more. Split clock puts the clock and up to 4 sensors on the left of the home page and its buttons on the right."),
      unconfirmedNote({ h, dev, name: "screen.layout" }),
    ];
  }

  // The device page's view of the screen's pages: small pictures and the way to the designer.
  function renderPagesTeaser(sdoc) {
    const shown = [
      ...(sdoc.screensaver?.enabled !== false ? [{ id: "screensaver", title: "Clock", type: "screensaver" }] : []),
      ...(sdoc.pages || []).filter((p) => !p.hidden && p.type !== "doorbell"),
      ...(sdoc.pages || []).filter((p) => p.hidden || p.type === "doorbell"),
    ];
    const MAX = 6;
    const sid = draft.display.screen_id || dev.id;
    return h(
      "div",
      { class: "pages-teaser-box" },
      h("h3", {}, "Pages"),
      h(
        "div",
        { class: "pages-teaser" },
        ...shown.slice(0, MAX).map((p) => h(
          "figure",
          {},
          pageThumbnail({ h, api, screenId: sid, doc: sdoc, pageId: p.id, kind: p.type, width: 200 }),
          h("figcaption", {}, p.title || p.id, h("span", { class: "hint" }, p.type === "screensaver" ? " · when idle" : ` · ${TYPE_LABELS[p.type] || p.type}`)),
        )),
        shown.length > MAX ? h("p", { class: "hint" }, `and ${shown.length - MAX} more`) : null,
      ),
      h("button", { type: "button", class: "primary", onclick: () => navigate(deviceHash(dev.id, "screen")) }, "Edit pages"),
    );
  }

  // Why "Show on the screen now" can't run yet, or "" when it can.
  function liveReason() {
    const sdoc = draft.display.doc;
    if (!dev.display.enabled || !dev.display.has_config) return "Save first: the screen hasn't got these pages yet.";
    if (!sdoc?.enabled) return "Switch the screen to Homespeak first (on the device page).";
    if (dirty) return "Save first: the screen shows saved pages only.";
    if (!dev.display.online) return "The screen isn't connected.";
    return "";
  }

  // #devices/<id>/screen: the Screen Designer, with the device's header and Save bar.
  function renderDesignerView() {
    const head = h(
      "div",
      { class: "editor-head" },
      h("div", { class: "crumb", role: "navigation", "aria-label": "Breadcrumb" },
        h("a", { href: "#devices", onclick: (e) => { e.preventDefault(); navigate("#devices"); } }, "Devices"),
        " / ",
        h("a", { href: deviceHash(dev.id), onclick: (e) => { e.preventDefault(); navigate(deviceHash(dev.id)); } }, draft.name || dev.id)),
      h("div", { class: "editor-head-row" },
        h("div", {},
          h("h2", { class: "page-title" }, "Screen pages"),
          h("p", { class: "hint" }, `${draft.name || dev.id} · changes show in the preview as you make them; nothing reaches the screen until you save.`)),
        controls.render()),
    );
    if (!draft.display.enabled || !draft.display.doc) {
      const why = !draft.display.enabled
        ? "This device's screen is off. Turn it on on the device page first."
        : displayLoadError
          ? `Could not load screens/${draft.display.screen_id}.yaml: ${displayLoadError}`
          : "Loading the screen's pages…";
      return { nodes: [head, h("div", { class: "panel" }, h("p", { class: displayLoadError ? "signin-err" : "muted" }, why),
        h("a", { href: deviceHash(dev.id), onclick: (e) => { e.preventDefault(); navigate(deviceHash(dev.id)); } }, "Back to the device"))], mount: null };
    }
    const container = h("div", { class: "designer-page" });
    const mount = () => {
      if (designer) designer.destroy();
      designer = mountScreenDesigner({
        h,
        api,
        toast,
        ask,
        container,
        screenId: draft.display.screen_id || dev.id,
        getScreenId: () => draft.display.screen_id || dev.id,
        doc: draft.display.doc,
        saved: dev.display.has_config ? dev.display.doc : null,
        haEntities,
        onChange: () => markDirty(),
        onErrorChange: (err) => { designerError = err; },
        device: dev,
        live: {
          reason: () => liveReason(),
          show: async (pageId) => {
            const why = liveReason();
            if (why) throw new Error(why);
            const res = await api("POST", `api/screens/${encodeURIComponent(draft.display.screen_id)}/show`, { page: pageId });
            toast(`Showing ${res.page} on the screen.`);
          },
          ring: async () => {
            const why = liveReason();
            if (why) throw new Error(why);
            const res = await api("POST", `api/screens/${encodeURIComponent(draft.display.screen_id)}/ring`, {});
            toast(`Rang ${res.page} on the screen.`);
          },
        },
      });
    };
    return { nodes: [head, container], mount };
  }

  // Hardware & history: what the device is and how it connects (facts, not inputs), its pairing, its history,
  // and removing it. Created once so redraws don't re-fetch or collapse it.
  const hardwareSection = (() => {
    const facts = h("dl", { class: "facts" },
      h("dt", {}, "Device ID"), h("dd", {}, h("code", {}, dev.id)));
    if (dev.voice.enabled) {
      facts.append(h("dt", {}, "Voice link"), h("dd", {}, dev.voice.connected
        ? [dev.voice.secure ? "Encrypted" : "Not encrypted", dev.voice.fw ? `firmware ${dev.voice.fw}` : "", dev.voice.busy ? "talking now" : ""].filter(Boolean).join(" · ")
        : "Not connected"));
      // Test mode (D155): for a while, this device hears and speaks with the local models only (Parakeet and
      // Supertonic), so test traffic costs no ElevenLabs credit. It ends by itself, or on a restart.
      const testBox = h("dd", {});
      let until = Number(dev.voice.test_mode_until) || 0;
      const setTest = async (minutes) => {
        try {
          const res = await api("POST", `api/devices/${encodeURIComponent(dev.id)}/test-mode`, { minutes });
          until = Number(res.test_mode_until) || 0;
          dev.voice.test_mode_until = until;
          toast(minutes > 0 ? "Test mode on: local speech only" : "Test mode off");
        } catch (e) {
          toast(`Couldn't change test mode: ${e.message || e}`, true);
        }
        drawTest();
        const head = root.querySelector(".editor-head");
        if (head) { head.replaceWith(renderHeader()); watchHead(); }   // its status line says test mode too
      };
      const drawTest = () => {
        const on = until * 1000 > Date.now();
        testBox.replaceChildren(
          on ? `Local speech only until ${new Date(until * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })} ` : "Off ",
          h("button", { type: "button", onclick: () => setTest(on ? 0 : 120) },
            on ? "Turn off" : "Local speech for 2 hours"),
          h("div", { class: "hint" }, "For testing: replies use the local voice and listening uses the local model, so no ElevenLabs credit is spent. It ends by itself."));
      };
      drawTest();
      facts.append(h("dt", {}, "Test mode"), testBox);
    }
    if (dev.display.enabled) {
      facts.append(h("dt", {}, "Screen link"), h("dd", {}, dev.display.online
        ? [(dev.display.live_protocol || dev.display.protocol) === "2" ? "Homespeak link" : "MQTT",
           dev.display.firmware ? `firmware ${dev.display.firmware}` : "", dev.display.page ? `showing ${dev.display.page}` : ""].filter(Boolean).join(" · ")
        : "Not connected"));
    }
    const cf = capsFacts(dev.caps);
    if (cf.has.length || cf.lacks.length || cf.unknown.length || cf.off.length) {
      const list = (items) => items.map((it, i) => [i ? " · " : "", h("span", { title: it.from }, it.text)]);
      facts.append(h("dt", {}, "What it can do"), h("dd", { class: "caps-facts" },
        cf.has.length ? h("div", {}, list(cf.has)) : null,
        cf.lacks.length ? h("div", { class: "hint" }, "Can't: ", list(cf.lacks)) : null,
        cf.off.length ? h("div", { class: "hint" }, "Switched off: ", list(cf.off)) : null,
        cf.unknown.length ? h("div", { class: "hint" }, "Not confirmed yet (it hasn't said): ", list(cf.unknown)) : null,
        dev.caps_seen_at ? h("div", { class: "hint" },
          `As it said when it last connected, ${new Date(dev.caps_seen_at * 1000).toLocaleString()}.`) : null));
    }
    const health = dev.voice.enabled && dev.voice.connected ? healthText(dev.voice.diag) : null;
    if (health) {
      facts.append(h("dt", {}, "Health"), h("dd", { class: health.cls }, health.text,
        h("div", { class: "hint" }, "As the device said when it last connected.")));
    }
    const link = dev.voice.enabled ? linkText(dev.voice.links) : null;
    if (link) {
      facts.append(h("dt", {}, "Link warning"), h("dd", { class: link.cls }, link.text,
        h("div", { class: "hint" }, link.hint)));
    }
    const fwText = firmwareText(dev.firmware);
    const ota = can(dev, "ota");
    if (ota.state === "yes" && ota.value === "app") {
      facts.append(h("dt", {}, "Firmware"), h("dd", {}, "The app updates itself."));
    } else if (fwText && capShown(dev, "ota")) {
      facts.append(h("dt", {}, "Firmware"), h("dd", {}, firmwareBox({ h, api, toast, ask, dev })));
    }
    const histBox = h("div", {}, h("p", { class: "muted" }, "Loading history…"));
    let histLoaded = false;
    const histScreenId = dev.display.screen_id || dev.display.disabled_screen;
    const screenHistBox = histScreenId && (dev.display.has_config || dev.display.has_saved_config)
      ? h("div", {}, h("p", { class: "muted" }, "Loading…")) : null;
    const history = h("details", {
      class: "advanced-box",
      ontoggle: (e) => {
        if (!e.target.open || histLoaded) return;
        histLoaded = true;
        loadHistory(histBox, "devices.yaml");
        if (screenHistBox) loadHistory(screenHistBox, `screens/${histScreenId}.yaml`);
      },
    },
    h("summary", {}, "History"),
    help("Every save, newest first. Restore puts a version back (the current one stays in the history)."),
    h("h3", {}, "This device"), histBox,
    screenHistBox ? [h("h3", {}, "Its screen pages"), screenHistBox] : null);
    return h(
      "section",
      { class: "panel editor-section" },
      h("h2", {}, "Hardware & history"),
      facts,
      pairedTokensSection({ h, api, toast, ask, deviceId: dev.id }),
      history,
      h("details", { class: "advanced-box" },
        h("summary", {}, "Remove this device"),
        h("div", { class: "danger-zone" },
          help("Homespeak forgets it, and its screen pages if it has any. History keeps a copy, so it can be restored."),
          h("button", { type: "button", class: "danger", onclick: doDelete }, `Remove ${dev.name || dev.id}`))),
    );
  })();

  function draw() {
    if (!root.isConnected) return;
    if (designer) {
      designer.destroy();
      designer = null;
    }
    if (view === "screen") {
      const { nodes, mount } = renderDesignerView();
      root.classList?.add("designer-view");
      root.replaceChildren(...nodes, renderEndSave());
      watchHead();
      if (mount) mount();
      return;
    }
    const { section: displaySection } = renderDisplaySection();
    root.replaceChildren(
      renderHeader(),
      renderGeneralSection(),
      renderVoiceSection(),
      displaySection,
      hardwareSection,
      renderEndSave(),
    );
    watchHead();
  }

  // The designer's sticky page list and preview sit below the (sticky) header: tell them its height.
  let headWatch = null;
  function watchHead() {
    const head = root.querySelector(".editor-head");
    if (!head || typeof ResizeObserver === "undefined") return;
    headWatch?.disconnect();
    headWatch = new ResizeObserver(() => root.style.setProperty("--edit-head", `${head.offsetHeight}px`));
    headWatch.observe(head);
  }

  draw();

  return () => {
    headWatch?.disconnect();
    if (designer) {
      designer.destroy();
      designer = null;
    }
  };
}
