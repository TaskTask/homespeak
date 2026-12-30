// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// What a device can do, from /api/devices' `caps` (core/capabilities.py, D124). Every page section asks `can()` or
// `shown()`, never a hello. The rule (Ryan, Dec 23 2026): an option the device can't do, for its hardware, its
// firmware or because it was switched off, is hidden; one not known yet (the device hasn't connected) still shows.

const UNKNOWN = { state: "unknown", value: null, source: "inferred", why: "", from: "", label: "", note: "" };

/** The answer for one capability: {state: yes | no | unknown, why, value, label, from, ...}. */
export function can(dev, name) {
  return (dev && dev.caps && dev.caps[name]) || { ...UNKNOWN, label: name };
}

/** Show an option that needs `name`: yes or unknown. */
export function shown(dev, name) {
  return can(dev, name).state !== "no";
}

/** Not confirmed yet: show the option with a note. */
export function unconfirmed(dev, name) {
  return can(dev, name).state === "unknown";
}

// Roles are the device's Voice and Screen switches, not something it reports.
const ROLES = new Set(["voice", "display"]);

function phrase(name, e) {
  if (name === "screen.size" && e.value && e.value.w) return `${e.value.w}×${e.value.h} screen`;
  if (name === "ota") {
    return { homespeak: "Firmware updates from Homespeak", app: "Updates itself (the app)" }[e.value] || "Firmware updates";
  }
  if (name === "screen.icons") return e.value === "subset" ? "Smaller icon set" : "Full icon set";
  return e.label;
}

/** The device page's "What it can do": what it has, what it lacks (with why), what's switched off, what isn't
 * known yet. A side the device hasn't got at all (screen features on a speaker) is left out, not listed as lacking. */
export function capsFacts(caps) {
  const out = { has: [], lacks: [], off: [], unknown: [] };
  for (const [name, e] of Object.entries(caps || {})) {
    if (ROLES.has(name) || name === "timers.show") continue;
    const item = { name, text: phrase(name, e), from: e.from || "" };
    if (e.state === "yes") out.has.push(item);
    else if (e.state === "unknown") out.unknown.push(item);
    else if (e.why === "off") out.off.push(item);
    else if (e.source !== "role") {
      out.lacks.push({ ...item, text: e.why === "firmware" ? `${e.label} (needs newer firmware)` : e.label });
    }
  }
  return out;
}

const WHY = {
  hardware: "its hardware can't do it",
  firmware: "its firmware doesn't support it yet",
  off: "it's switched off for this device",
};

/** Why the device can't do `name`, in words ("its firmware doesn't support it yet"). */
export function whyNot(dev, name) {
  return WHY[can(dev, name).why] || WHY.hardware;
}

/** A setting the device can no longer do is kept, never dropped (Ryan, Dec 23): this says so, with what happens
 * instead and a Remove button. `what` names the setting ("Photos when idle"), `instead` what the device does. */
export function keptNote({ h, dev, name, what, instead, onRemove }) {
  return h("div", { class: "warn-box kept-setting", role: "note" },
    h("p", {}, `${what} is set, but ${dev.name || dev.id || "this device"} can't use it: ${whyNot(dev, name)}`,
      instead ? `, so it ${instead}.` : "."),
    h("button", { type: "button", class: "btn-sm", onclick: onRemove }, "Remove"));
}

/** Shown under an option the device hasn't confirmed yet (it hasn't connected, or doesn't say). */
export function unconfirmedNote({ h, dev, name }) {
  if (!unconfirmed(dev, name)) return null;
  return h("p", { class: "hint" }, "Not confirmed yet: the device hasn't said whether it can do this.");
}

/** The icon font the screen draws with: "subset" (the CrowPanel 7.0's smaller set) or "full". The board in the file
 * being edited when there is one (the save checks icons against it, and the owner may have just changed it), else
 * caps `screen.icons` (from the board the screen reported). */
export function iconSet(dev, board = "") {
  if (board) return board === "crowpanel-7" ? "subset" : "full";
  const e = can(dev, "screen.icons");
  return e.state === "yes" && e.value ? e.value : "full";
}

/** An icon the screen would draw nothing for: not in `names` (a Set of "mdi:..." names, its subset). Empty, a
 * template ("{...}") or no list yet: never (the save checks it again, screens/model.py). */
export function iconMissing(icon, names) {
  const v = String(icon || "").trim();
  if (!v || v.startsWith("{") || !names) return false;
  return !names.has(v.startsWith("mdi:") ? v : `mdi:${v}`);
}
