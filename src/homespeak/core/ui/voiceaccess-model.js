// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Voice access, the page's logic without the DOM (node tests: tests/js/voiceaccess.test.mjs). The server sends every
// Home Assistant entity with whether voice uses it; the page keeps the person's changes as a draft until Save.

// The filters, in plain words. "Locks and doors" are the ones safe mode keeps to status and lock/close.
export const KINDS = [
  { id: "light", label: "Lights", domains: ["light"] },
  { id: "switch", label: "Switches", domains: ["switch", "input_boolean"] },
  { id: "cover", label: "Shades and covers", domains: ["cover"] },
  { id: "climate", label: "Climate and fans", domains: ["climate", "fan", "humidifier", "water_heater"] },
  { id: "media", label: "Speakers and TVs", domains: ["media_player"] },
  { id: "scene", label: "Scenes and scripts", domains: ["scene", "script"] },
  { id: "sensor", label: "Sensors", domains: ["sensor", "binary_sensor"] },
  { id: "security", label: "Locks and doors", domains: ["lock", "alarm_control_panel"] },
];
const KIND_OF = Object.fromEntries(KINDS.flatMap((k) => k.domains.map((d) => [d, k.id])));

export function kindOf(e) {
  if (e.security) return "security";
  return KIND_OF[e.domain] || "other";
}

// What safe mode lets voice do with a security device, next to its toggle (ha/safety.py).
export function safetyNote(security) {
  if (security === "lock") return "Safe mode: voice can lock it and say if it's locked, never unlock it.";
  if (security === "garage") return "Safe mode: voice can close it and say if it's open, never open it.";
  if (security === "status") return "Safe mode: voice can only say how it is, never change it.";
  return "";
}

const words = (s) => String(s || "").toLowerCase().split(/\s+/).filter(Boolean);

/** The draft: entity id -> {on, names?, room?} for what the person changed and not yet saved. */
export function makeDraft() {
  const m = new Map();
  return {
    map: m,
    get size() { return m.size; },
    clear() { m.clear(); },
    on(e) { return m.has(e.entity_id) && "on" in m.get(e.entity_id) ? m.get(e.entity_id).on : e.on; },
    names(e) { return m.has(e.entity_id) && "names" in m.get(e.entity_id) ? m.get(e.entity_id).names : e.names; },
    setOn(e, on) {
      const cur = { ...(m.get(e.entity_id) || {}), on };
      if (on === e.on && !("names" in cur)) m.delete(e.entity_id);
      else m.set(e.entity_id, cur);
    },
    setNames(e, names) {
      const cur = { ...(m.get(e.entity_id) || {}) };
      if (JSON.stringify(names) === JSON.stringify(e.names)) delete cur.names;
      else cur.names = names;
      if (!("on" in cur)) cur.on = e.on;
      if (cur.on === e.on && !("names" in cur)) m.delete(e.entity_id);
      else m.set(e.entity_id, cur);
    },
    /** What PUT api/voice-access takes. A spoken name change turns the entity on (it is listed with them). */
    changes() {
      return [...m.entries()].map(([entity_id, c]) => {
        const out = { entity_id, on: c.on };
        if (c.on && "names" in c) out.names = c.names;
        return out;
      });
    },
  };
}

/** Whether an entity shows with these filters: search words, kinds, and "on / off / missing / all". */
export function matches(e, { text = "", kinds = new Set(), show = "all", extras = false, draft = null } = {}) {
  if (!extras && (e.hidden || e.category) && !e.on) return false;
  if (kinds.size && !kinds.has(kindOf(e))) return false;
  const on = draft ? draft.on(e) : e.on;
  if (show === "on" && !on) return false;
  if (show === "off" && on) return false;
  if (show === "missing" && !(e.missing && !on)) return false;
  const ws = words(text);
  if (!ws.length) return true;
  const hay = `${e.name} ${e.entity_id} ${(e.names || []).join(" ")} ${(e.aliases || []).join(" ")} ${e.area_name || ""} ${e.device_name || ""}`.toLowerCase();
  return ws.every((w) => hay.includes(w));
}

/**
 * Areas, each with its devices (each with its entities) and the entities that have no device: only what the
 * filters let through. Areas sorted by name, "No area" last; the count of what voice uses per area.
 */
export function group(data, filters = {}) {
  const areaName = Object.fromEntries((data.areas || []).map((a) => [a.id, a.name]));
  const devName = Object.fromEntries((data.devices || []).map((d) => [d.id, d.name]));
  const areas = new Map();
  const draft = filters.draft;
  for (const raw of data.entities || []) {
    const e = { ...raw, area_name: areaName[raw.area_id] || "", device_name: devName[raw.device_id] || "" };
    if (!matches(e, filters)) continue;
    const key = e.area_id || "";
    if (!areas.has(key)) areas.set(key, { id: key, name: areaName[key] || (key ? key : "No area"), devices: new Map(), loose: [], on: 0, total: 0 });
    const a = areas.get(key);
    a.total += 1;
    if (draft ? draft.on(e) : e.on) a.on += 1;
    if (e.device_id) {
      if (!a.devices.has(e.device_id)) a.devices.set(e.device_id, { id: e.device_id, name: e.device_name || e.name, entities: [] });
      a.devices.get(e.device_id).entities.push(e);
    } else a.loose.push(e);
  }
  const out = [...areas.values()].map((a) => {
    const devices = [...a.devices.values()].sort((x, y) => x.name.localeCompare(y.name));
    // a device with one entity reads better as just that entity
    const loose = [...a.loose, ...devices.filter((d) => d.entities.length === 1).map((d) => d.entities[0])];
    return { ...a, devices: devices.filter((d) => d.entities.length > 1),
             loose: loose.sort((x, y) => x.name.localeCompare(y.name)) };
  });
  return out.sort((x, y) => (!x.id) - (!y.id) || x.name.localeCompare(y.name));
}

/** A device's switch: on when every entity shown is on, off when none, mixed otherwise. */
export function deviceState(entities, draft) {
  const n = entities.filter((e) => (draft ? draft.on(e) : e.on)).length;
  return n === 0 ? "off" : n === entities.length ? "on" : "mixed";
}

export function splitNames(text) {
  const seen = new Set();
  const out = [];
  for (const raw of String(text || "").split(",")) {
    const n = raw.trim().replace(/\s+/g, " ");
    if (n && !seen.has(n.toLowerCase())) { seen.add(n.toLowerCase()); out.push(n); }
  }
  return out;
}

/** The "missing" hint's words: "3 lights and a switch in rooms voice already uses aren't on for voice." */
export function missingSummary(data) {
  const ids = new Set(data.missing || []);
  const rows = (data.entities || []).filter((e) => ids.has(e.entity_id));
  if (!rows.length) return "";
  const n = { light: 0, switch: 0, cover: 0 };
  for (const e of rows) n[e.domain] = (n[e.domain] || 0) + 1;
  const part = (k, one, many) => (n[k] ? (n[k] === 1 ? `a ${one}` : `${n[k]} ${many}`) : "");
  const parts = [part("light", "light", "lights"), part("switch", "switch", "switches"), part("cover", "shade or cover", "shades and covers")].filter(Boolean);
  const list = parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts[0];
  return `${list.charAt(0).toUpperCase()}${list.slice(1)} in rooms voice already uses ${rows.length === 1 ? "isn't" : "aren't"} on for voice.`;
}
