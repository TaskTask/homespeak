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
