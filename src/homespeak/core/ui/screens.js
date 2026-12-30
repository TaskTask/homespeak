// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Clean-room MIT embedded Screen Designer for Homespeak.
// Uses the MIT firmware WASM preview (homespeak-hardware tools/web via ./preview/nightstand-ui.js)
// with automatic debounced updates, visual page-type thumbnails, and structured card editors.

import { iconMissing, iconSet, keptNote, shown as capShown, unconfirmedNote } from "./caps.js";

export const BOARDS = [
  { id: "sunton-4.3", label: 'Sunton 4.3" (800×480)', width: 800, height: 480 },
  { id: "crowpanel-7", label: 'Elecrow CrowPanel 7.0" (800×480)', width: 800, height: 480 },
  { id: "waveshare-7b", label: 'Waveshare 7B (1024×600)', width: 1024, height: 600 },
  { id: "rpi-hdmi-1024x600", label: 'Raspberry Pi screen (1024×600)', width: 1024, height: 600 },
];
const BOARD_IDS = BOARDS.map((b) => b.id);

/** The board the preview draws as: the screen's own when the page has a preview for it; else (a board this page
 * doesn't know, like the Pi screen app) the one nearest the size the screen reported (caps `screen.size`, D124),
 * so the pages are laid out at about its size; else the Sunton 4.3". */
export function previewBoard(board, size) {
  if (BOARD_IDS.includes(board)) return board;
  if (size && size.w > 0 && size.h > 0) {
    const off = (b) => Math.abs(Math.log(b.width / size.w)) + Math.abs(Math.log(b.height / size.h));
    return BOARDS.reduce((best, b) => (off(b) < off(best) ? b : best)).id;
  }
  return "sunton-4.3";
}

const HVAC_MODES = ["off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"];
const DATA_LAYOUTS = [
  { id: "full", label: "Full" },
  { id: "top-bottom", label: "Top / Bottom" },
  { id: "columns", label: "2 Columns" },
  { id: "columns-60", label: "60 / 40" },
  { id: "grid", label: "2×2 Grid" },
];
const SECTION_TYPES = [
  { id: "stats", label: "Stats", desc: "Key numeric metrics with optional sparklines and thresholds" },
  { id: "status", label: "Status", desc: "Up / warn / down status indicators" },
  { id: "gauge", label: "Gauge", desc: "Min-to-max progress bars and readings" },
  { id: "trend", label: "Trend", desc: "Focused single-entity sparkline chart" },
  { id: "alerts", label: "Alerts", desc: "Conditional alert rules and footer notes" },
];

// The types a page can be, in the words the designer uses (the type ids stay what the YAML says).
export const TYPE_LABELS = { grid: "Buttons", entities: "List", thermo: "Thermostat", data: "Dashboard",
  doorbell: "Doorbell camera" };
export const TYPE_HELP = {
  grid: "Big buttons that switch things on and off or open another page.",
  entities: "Rows with a control each: lights, blinds, readings.",
  thermo: "One thermostat with its target temperature and modes.",
  data: "Numbers, gauges and alerts from Home Assistant sensors.",
  doorbell: "Pops up with the camera when the doorbell rings.",
};

// One preset per type ("Home / Quick Grid" and "Tile Grid" were both grid pages; they are one, Buttons).
const PAGE_PRESETS = ["grid", "entities", "thermo", "data", "doorbell"].map((type) => ({
  key: type,
  type,
  label: TYPE_LABELS[type],
  desc: TYPE_HELP[type],
  defaultTitle: { grid: "Home", entities: "Controls", thermo: "Climate", data: "Dashboard", doorbell: "Doorbell" }[type],
}));

// Cache one Emscripten WASM Screen instance per board across previews (each allocates ~32 MB).
const screenCache = new Map();

export async function getScreen(board) {
  const key = BOARD_IDS.includes(board) ? board : "sunton-4.3";
  if (!screenCache.has(key)) {
    screenCache.set(
      key,
      (async () => {
        const { createScreen } = await import("./preview/nightstand-ui.js");
        return createScreen(key);
      })().catch((e) => {
        screenCache.delete(key);
        throw e;
      }),
    );
  }
  return screenCache.get(key);
}

// Small pictures of pages as the screen draws them (the firmware's own UI, in WASM), for the page strip and the
// device page. One at a time, since every one shares the board's WASM instance; each is cached by what it shows.
const thumbCache = new Map();
let thumbQueue = Promise.resolve();

function thumbKey(doc, pageId) {
  const pg = pageId === "screensaver" ? null : (doc.pages || []).find((p) => p.id === pageId);
  const own = pg ? pg : { time_format: doc.time_format, date_format: doc.date_format };
  return JSON.stringify([doc.board, doc.background, doc.default_page, pageId, own]);
}

/** A data: URL of `pageId` drawn small, or "" when it can't be drawn (no WASM, no canvas, a bad page). */
export function pageThumbnailUrl({ api, screenId, doc, pageId, width = 160 }) {
  const key = thumbKey(doc, pageId) + width;
  if (thumbCache.has(key)) return thumbCache.get(key);
  const snapshot = cloneJson(doc);
  const job = thumbQueue.then(async () => {
    if (typeof document === "undefined") return "";
    const big = document.createElement("canvas");
    const small = document.createElement("canvas");
    if (typeof small.getContext !== "function") return "";
    const res = await api("POST", `api/screens/${encodeURIComponent(screenId || "preview")}/preview`, { page: pageId, doc: snapshot });
    const screen = await getScreen(snapshot.board || "sunton-4.3");
    big.width = screen.width;
    big.height = screen.height;
    screen.reset().feed(res.messages || []).draw(big);
    small.width = width;
    small.height = Math.round((width * screen.height) / screen.width);
    small.getContext("2d").drawImage(big, 0, 0, small.width, small.height);
    return small.toDataURL("image/png");
  }).catch(() => "");
  thumbQueue = job;
  thumbCache.set(key, job);
  if (thumbCache.size > 200) thumbCache.delete(thumbCache.keys().next().value);
  return job;
}

/** An <img> of the page that fills in when drawn; until then (or if it can't be) the type's sketch. */
export function pageThumbnail({ h, api, screenId, doc, pageId, kind, width = 160 }) {
  const box = h("span", { class: "thumb" }, pageTypeThumbnail(kind || "grid", "sm"));
  pageThumbnailUrl({ api, screenId, doc, pageId, width }).then((url) => {
    if (url) box.replaceChildren(h("img", { src: url, alt: "" }));
  });
  return box;
}

export function blankScreenDoc(name, pairedVoice = "", board = "sunton-4.3") {
  return {
    enabled: false,
    topic: name,
    locale: "en",
    time_zone: "UTC",
    time_format: "%H:%M",
    date_format: "%a %-d %b",
    sleep_timeout: 20,
    sleep_brightness: 10,
    screen_brightness: 100,
    background: "ha-dark",
    density: "comfortable",
    home_layout: "classic",
    default_page: "home",
    board: BOARD_IDS.includes(board) ? board : "sunton-4.3",
    host: "",
    paired_voice: pairedVoice || "",
    protocol: "1.0",
    screensaver: { enabled: true },
    pages: [
      {
        id: "home",
        type: "grid",
        title: "Home",
        hidden: false,
        items: [{ entity: "light.example", name: "Light", icon: "" }],
      },
    ],
  };
}

function uniquePageId(base, pages) {
  const used = new Set((pages || []).map((p) => p.id));
  const clean = String(base || "page").toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^[^a-z0-9]+/, "") || "page";
  if (!used.has(clean)) return clean;
  let n = 2;
  while (used.has(`${clean}-${n}`)) n += 1;
  return `${clean}-${n}`;
}

// A new page's ID is made from its title (and never changes after: buttons open it by ID).
export function createBlankPage(preset, pages) {
  const title = preset.type === "grid" && (pages || []).some((p) => p.type === "grid") ? "Buttons" : preset.defaultTitle;
  const id = uniquePageId(title, pages);
  const page = { id, type: preset.type, title, hidden: false };
  if (preset.type === "grid" || preset.type === "entities") {
    page.items = [{ entity: "light.example", name: "Light", icon: "" }];
  } else if (preset.type === "thermo") {
    page.entity = "climate.example";
    page.modes = ["off", "heat", "cool"];
  } else if (preset.type === "doorbell") {
    page.doorbell = "binary_sensor.doorbell";
    page.camera = "camera.front_door";
    page.timeout = 30;
    page.popup = "quietHours";
    page.quiet_start = "22:00";
    page.quiet_end = "07:00";
  } else if (preset.type === "data") {
    page.layout = "full";
    page.sections = [createBlankSection("stats")];
  }
  return page;
}

function createBlankSection(type) {
  if (type === "stats") {
    return {
      type: "stats",
      title: "Metrics",
      entities: [{ entity: "sensor.example", name: "Metric", unit: "" }],
    };
  }
  if (type === "status") {
    return {
      type: "status",
      title: "Status",
      entities: [{ entity: "binary_sensor.example", name: "Status" }],
    };
  }
  if (type === "gauge") {
    return {
      type: "gauge",
      title: "Levels",
      entities: [{ entity: "sensor.example", name: "Level", min: 0, max: 100, unit: "%" }],
    };
  }
  if (type === "trend") {
    return {
      type: "trend",
      title: "Trend",
      entity: "sensor.example",
      name: "History",
    };
  }
  return {
    type: "alerts",
    title: "Alerts",
    rules: [{ entity: "binary_sensor.example", state: "on", severity: "warning", title: "Alert" }],
    footer: [],
  };
}

// ------------------------------------------------------------------ changing a page's type
// The fields each page type keeps (besides id, type, title, hidden and up_icon); the server refuses the others.
export const PAGE_TYPE_FIELDS = {
  grid: ["items"],
  entities: ["items"],
  thermo: ["entity", "modes", "nav"],
  doorbell: ["doorbell", "camera", "timeout", "popup", "quiet_start", "quiet_end"],
  data: ["layout", "sections"],
};
const TYPE_NAMES = { grid: "tile grid", entities: "entities list", thermo: "thermostat", data: "data dashboard",
  doorbell: "doorbell camera" };
const domainOf = (entity) => String(entity || "").split(".", 1)[0];
const isDoorbellEntity = (e) => domainOf(e) === "event" || (domainOf(e) === "binary_sensor" && /door_?bell|ding/.test(e));

// Every entity a page shows, in order, without repeats: [{entity, name, icon?, action?}]. Spacers and empty rows
// are left out; navigate.* links are kept (only grid and entities pages can show them).
function pageEntities(pg) {
  const out = [];
  const seen = new Set();
  const add = (row) => {
    const entity = String(row?.entity || "").trim();
    if (!entity || entity === "delete" || seen.has(entity)) return;
    seen.add(entity);
    const keep = { entity, name: row.name || "" };
    if (row.icon) keep.icon = row.icon;
    if (row.action) keep.action = row.action;
    out.push(keep);
  };
  if (pg.type === "grid" || pg.type === "entities") (pg.items || []).forEach(add);
  else if (pg.type === "thermo") add({ entity: pg.entity, name: pg.title || "" });
  else if (pg.type === "doorbell") [pg.doorbell, pg.camera].forEach((entity) => add({ entity }));
  else if (pg.type === "data") {
    for (const sec of pg.sections || []) {
      if (sec.type === "trend") add({ entity: sec.entity, name: sec.name || "" });
      else if (sec.type !== "alerts") (sec.entities || []).forEach(add);
    }
  }
  return out;
}

/**
 * `doc.page_groups` with what a save would refuse left out: pages that are gone, not hidden, a doorbell, or already in
 * a group, and groups of fewer than two. Called on every edit, so deleting a page or making it swiped tidies its group.
 */
export function cleanPageGroups(doc) {
  const byId = new Map((doc.pages || []).map((p) => [p.id, p]));
  const seen = new Set();
  const out = [];
  for (const group of Array.isArray(doc.page_groups) ? doc.page_groups : []) {
    const kept = (Array.isArray(group) ? group : []).filter((id) => {
      const p = byId.get(id);
      if (!p || !p.hidden || p.type === "doorbell" || seen.has(id)) return false;
      seen.add(id);
      return true;
    });
    if (kept.length >= 2) out.push(kept);
  }
  return out;
}

export const pageGroupOf = (doc, id) => (doc.page_groups || []).find((g) => g.includes(id)) || null;

// A page's own `nav` button opens `id` only where the screen draws it: on a hidden page (a swiped one shows arrows).
const navOpens = (p, id) => !!p.hidden && p.nav?.entity === `navigate.${id}`;

const rowLabel = (row) => (row.name ? `${row.name} (${row.entity})` : row.entity);

/**
 * Turn `pg` into a page of `newType`, keeping what fits: the id (so navigate.<id> links still open it), the title,
 * the hidden flag and back icon, and every entity the new type can show. Nothing is changed in place.
 * Returns { page, dropped, notes, defaultPage }: `dropped` lists, in words, what the new type cannot keep (ask
 * before applying when it is not empty); `notes` are placeholders to fill in; `defaultPage` is doc.default_page
 * afterwards (a doorbell page is never the default).
 */
export function changePageType(pg, newType, doc = {}) {
  if (!PAGE_TYPE_FIELDS[newType]) throw new Error(`unknown page type ${newType}`);
  const dropped = [];
  const notes = [];
  const page = { id: pg.id, type: newType, title: pg.title || pg.id, hidden: !!pg.hidden };
  if (pg.up_icon) page.up_icon = pg.up_icon;
  let defaultPage = doc.default_page || "";
  if (newType === pg.type) return { page: cloneJson(pg), dropped, notes, defaultPage };

  const rows = pageEntities(pg);
  const used = new Set();
  const take = (row) => { used.add(row.entity); return row; };
  const spacers = (pg.type === "grid" || pg.type === "entities")
    ? (pg.items || []).filter((it) => it.entity === "delete").length : 0;

  if (newType === "grid" || newType === "entities") {
    rows.forEach(take);
    // grid <-> entities keeps the items as they are (order, spacers, icons, mute); other types give one per entity
    page.items = (pg.type === "grid" || pg.type === "entities")
      ? cloneJson((pg.items || []).filter((it) => String(it.entity || "").trim()))
      : rows.map((r) => cloneJson(r));
    if (!page.items.length) {
      page.items = [{ entity: "light.example", name: "Light", icon: "" }];
      notes.push("Add the tiles: it starts with a placeholder light.example.");
    }
  } else if (newType === "thermo") {
    const climate = rows.find((r) => domainOf(r.entity) === "climate");
    if (climate) page.entity = take(climate).entity;
    else {
      page.entity = "climate.example";
      notes.push("Pick the climate entity: it starts with a placeholder climate.example.");
    }
    page.modes = ["off", "heat", "cool"];
  } else if (newType === "doorbell") {
    const bell = rows.find((r) => isDoorbellEntity(r.entity));
    const cam = rows.find((r) => domainOf(r.entity) === "camera");
    page.doorbell = bell ? take(bell).entity : "binary_sensor.doorbell";
    page.camera = cam ? take(cam).entity : "camera.front_door";
    if (!bell) notes.push("Pick the doorbell sensor: it starts with a placeholder binary_sensor.doorbell.");
    if (!cam) notes.push("Pick the camera: it starts with a placeholder camera.front_door.");
    Object.assign(page, { timeout: 30, popup: "quietHours", quiet_start: "22:00", quiet_end: "07:00" });
    delete page.up_icon;
    page.hidden = false;
    if (pg.hidden) dropped.push("Hidden from carousel: a doorbell page only pops up when the bell rings");
    if (pg.up_icon) dropped.push(`Back-to-home icon ${pg.up_icon}`);
    if (defaultPage === pg.id) {
      defaultPage = (doc.pages || []).find((p) => p.id !== pg.id && p.type !== "doorbell")?.id || "";
      dropped.push(defaultPage
        ? `Default page: "${defaultPage}" becomes the default (a doorbell page never is)`
        : "Default page: the display has no default page afterwards (a doorbell page never is)");
    }
    const links = (doc.pages || []).filter((p) => p.id !== pg.id
      && ((p.items || []).some((it) => it.entity === `navigate.${pg.id}`) || navOpens(p, pg.id))).length;
    if (links) notes.push(`${links} page${links === 1 ? "" : "s"} link${links === 1 ? "s" : ""} here; a doorbell page normally only opens when the bell rings.`);
  } else if (newType === "data") {
    // Numbers go to a stats section; anything else whose state reads well (lights, switches, binary sensors,
    // climate) to a status section. Links to other pages cannot go on a data page.
    const stats = rows.filter((r) => domainOf(r.entity) === "sensor");
    const status = rows.filter((r) => domainOf(r.entity) !== "sensor" && domainOf(r.entity) !== "navigate"
      && domainOf(r.entity) !== "camera" && domainOf(r.entity) !== "event");
    page.layout = "full";
    page.sections = [];
    if (stats.length) {
      page.sections.push({ type: "stats", title: "Metrics",
        entities: stats.map((r) => ({ entity: take(r).entity, name: r.name || "", unit: "" })) });
    }
    if (status.length) {
      page.sections.push({ type: "status", title: "Status",
        entities: status.map((r) => ({ entity: take(r).entity, name: r.name || "" })) });
    }
    if (page.sections.length === 2) page.layout = "top-bottom";
    if (!page.sections.length) {
      page.sections = [createBlankSection("stats")];
      notes.push("Add the metrics: it starts with a placeholder sensor.example.");
    }
  }

  // What the new type cannot keep, in words.
  const lost = rows.filter((r) => !used.has(r.entity));
  const links = lost.filter((r) => domainOf(r.entity) === "navigate");
  const others = lost.filter((r) => domainOf(r.entity) !== "navigate");
  if (others.length) dropped.push(`Entities a ${TYPE_NAMES[newType]} can't show: ${others.map(rowLabel).join(", ")}`);
  if (links.length) dropped.push(`Links to other pages: ${links.map(rowLabel).join(", ")}`);
  if (spacers && newType !== "grid" && newType !== "entities") {
    dropped.push(`${spacers} blank spacer tile${spacers === 1 ? "" : "s"}`);
  }
  const keptItems = newType === "grid" || newType === "entities";
  if ((pg.type === "grid" || pg.type === "entities") && !keptItems) {
    const icons = (pg.items || []).filter((it) => it.icon && it.entity !== "delete").length;
    if (icons) dropped.push(`Tile icons (${icons})`);
    if ((pg.items || []).some((it) => it.action === "mute")) dropped.push("The microphone mute tile action");
  }
  if (pg.type === "thermo" && (pg.modes || []).length) dropped.push(`HVAC modes: ${pg.modes.join(", ")}`);
  if (pg.type === "thermo" && pg.nav?.entity) {
    const target = String(pg.nav.entity).slice("navigate.".length);
    const tp = (doc.pages || []).find((p) => p.id === target);
    dropped.push(`Button to another page: ${tp ? tp.title || tp.id : target}`);
  }
  if (pg.type === "doorbell") {
    const q = pg.popup === "quietHours" ? ` (quiet ${pg.quiet_start}–${pg.quiet_end})` : "";
    dropped.push(`Doorbell popup settings: ${pg.popup || "always"}${q}, ${pg.timeout ?? 30} s timeout`);
  }
  if (pg.type === "data") {
    const alerts = (pg.sections || []).filter((s) => s.type === "alerts");
    if (alerts.length) dropped.push(`Alert rules (${alerts.reduce((n, s) => n + (s.rules || []).length, 0)}) and footer notes`);
    const extras = [];
    if ((pg.layout || "full") !== "full") extras.push(`layout ${pg.layout}`);
    if ((pg.sections || []).some((s) => (s.entities || []).some((e) => e.unit || e.thresholds || e.min !== undefined
      || e.max !== undefined))) extras.push("units, ranges and thresholds");
    if ((pg.sections || []).some((s) => s.title)) extras.push("section titles");
    if (extras.length) dropped.push(`Dashboard settings: ${extras.join(", ")}`);
  }
  return { page, dropped, notes, defaultPage };
}

function num(value, fallback) {
  if (typeof value === "number" && !Number.isNaN(value)) return value;
  if (typeof value === "string" && value.trim() !== "" && !Number.isNaN(Number(value))) return Number(value);
  return fallback;
}

function optNum(raw) {
  const t = String(raw ?? "").trim();
  if (t === "") return undefined;
  const n = Number(t);
  return Number.isNaN(n) ? undefined : n;
}

function cloneJson(obj) {
  return JSON.parse(JSON.stringify(obj));
}

/** Where else a data page row's entity shows on this screen: rows in other sections and alert rules, on any data
 * page. Taking a row out of a status list leaves these, so the line still shows (an alert like "... not mounted").
 * `keep` is the row being removed, left out of the list. Each use is { list, item, where }. */
export function otherEntityUses(doc, entity, keep = null) {
  const uses = [];
  if (!entity) return uses;
  for (const pg of doc.pages || []) {
    if (pg.type !== "data") continue;
    for (const sec of pg.sections || []) {
      const at = `${pg.title || pg.id}, ${sec.title || sec.type}`;
      if (sec.type === "alerts") {
        for (const rule of sec.rules || []) {
          if (rule.entity === entity) uses.push({ list: sec.rules, item: rule, where: `Alert "${rule.title || entity}" (${at})` });
        }
      } else if (Array.isArray(sec.entities)) {
        for (const row of sec.entities) {
          if (row !== keep && row.entity === entity) uses.push({ list: sec.entities, item: row, where: `${row.name || entity} (${at})` });
        }
      }
    }
  }
  return uses;
}

/** JSON with sorted keys, so a section edited back to what was saved compares equal. */
function stableJson(v) {
  if (Array.isArray(v)) return `[${v.map(stableJson).join(",")}]`;
  if (v && typeof v === "object") return `{${Object.keys(v).sort().map((k) => `${JSON.stringify(k)}:${stableJson(v[k])}`).join(",")}}`;
  return JSON.stringify(v ?? null);
}

/** What a collapsed data section says on its header: how many rows or rules, or what a trend shows. */
export function sectionSummary(sec) {
  const n = (count, one, many) => `${count} ${count === 1 ? one : many}`;
  if (sec.type === "alerts") return n((sec.rules || []).length, "rule", "rules");
  if (sec.type === "trend") return sec.name || sec.entity || "no entity";
  return n((sec.entities || []).length, "row", "rows");
}

/** Whether section `idx` of page `pageId` differs from the saved screen (no saved screen: nothing to compare). */
export function sectionChanged(saved, pageId, idx, sec) {
  if (!saved) return false;
  const pg = (saved.pages || []).find((p) => p.id === pageId);
  const was = pg && pg.type === "data" ? (pg.sections || [])[idx] : undefined;
  return was === undefined || stableJson(was) !== stableJson(sec);
}

/** The page index and section index a save or preview error names ("pages[2] (lab).sections[1].entities[0]..."). */
export function sectionInError(message) {
  const m = /pages\[(\d+)\][^.]*\.sections\[(\d+)\]/.exec(String(message || ""));
  return m ? { page: Number(m[1]), section: Number(m[2]) } : null;
}

// ------------------------------------------------------------------ clean-room SVG mini-thumbnails
function svgNode(tag, attrs = {}, kids = []) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) el.setAttribute(k, String(v));
  }
  for (const kid of kids) {
    if (kid) el.appendChild(typeof kid === "string" ? document.createTextNode(kid) : kid);
  }
  return el;
}

export function pageTypeThumbnail(kind, size = "md") {
  const w = size === "sm" ? 44 : 84;
  const hgt = size === "sm" ? 28 : 52;
  const body = [
    svgNode("rect", { x: 1, y: 1, width: 82, height: 50, rx: 6, fill: "#132229", stroke: "#2b4955", "stroke-width": 1.5 }),
  ];

  if (kind === "screensaver") {
    body.push(
      svgNode("text", { x: 42, y: 30, "text-anchor": "middle", fill: "#f7c873", "font-size": 17, "font-weight": 700, "font-family": "system-ui, sans-serif" }, ["09:42"]),
      svgNode("rect", { x: 25, y: 36, width: 34, height: 4, rx: 2, fill: "#5a7d8a" }),
    );
  } else if (kind === "home" || kind === "grid") {
    body.push(svgNode("rect", { x: 8, y: 6, width: 24, height: 4, rx: 2, fill: "#7fa4b2" }));
    const cols = 3;
    const rows = 2;
    for (let r = 0; r < rows; r += 1) {
      for (let c = 0; c < cols; c += 1) {
        const x = 8 + c * 23;
        const y = 14 + r * 17;
        const active = r === 0 && c === 0;
        body.push(
          svgNode("rect", {
            x, y, width: 19, height: 13, rx: 3,
            fill: active ? "#245c6e" : "#1c333d",
            stroke: active ? "#f7c873" : "#2f5160",
            "stroke-width": 1,
          }),
          svgNode("circle", { cx: x + 9.5, cy: y + 6.5, r: 2.5, fill: active ? "#f7c873" : "#89aab6" }),
        );
      }
    }
  } else if (kind === "entities") {
    body.push(svgNode("rect", { x: 8, y: 6, width: 28, height: 4, rx: 2, fill: "#7fa4b2" }));
    for (let r = 0; r < 3; r += 1) {
      const y = 14 + r * 11;
      const on = r === 0;
      body.push(
        svgNode("rect", { x: 8, y, width: 68, height: 8, rx: 2.5, fill: "#1c333d" }),
        svgNode("circle", { cx: 14, cy: y + 4, r: 2, fill: on ? "#f7c873" : "#7fa4b2" }),
        svgNode("rect", { x: 20, y: y + 2.5, width: 28, height: 3, rx: 1.5, fill: "#b7cdd5" }),
        svgNode("rect", { x: 62, y: y + 2, width: 10, height: 4, rx: 2, fill: on ? "#6cc28f" : "#3a5661" }),
      );
    }
  } else if (kind === "thermo") {
    body.push(
      svgNode("circle", { cx: 34, cy: 27, r: 15, fill: "none", stroke: "#2d4c59", "stroke-width": 3.5 }),
      svgNode("path", { d: "M 23 37 A 15 15 0 1 1 46 35", fill: "none", stroke: "#f7c873", "stroke-width": 3.5, "stroke-linecap": "round" }),
      svgNode("text", { x: 34, y: 31, "text-anchor": "middle", fill: "#eef5f7", "font-size": 10, "font-weight": 700, "font-family": "system-ui, sans-serif" }, ["70°"]),
      svgNode("rect", { x: 58, y: 12, width: 16, height: 7, rx: 3, fill: "#245c6e" }),
      svgNode("rect", { x: 58, y: 23, width: 16, height: 7, rx: 3, fill: "#1c333d" }),
      svgNode("rect", { x: 58, y: 34, width: 16, height: 7, rx: 3, fill: "#1c333d" }),
    );
  } else if (kind === "data") {
    body.push(
      svgNode("rect", { x: 7, y: 7, width: 32, height: 17, rx: 3, fill: "#1c333d", stroke: "#2e4e5c", "stroke-width": 1 }),
      svgNode("rect", { x: 43, y: 7, width: 32, height: 17, rx: 3, fill: "#1c333d", stroke: "#2e4e5c", "stroke-width": 1 }),
      svgNode("rect", { x: 11, y: 12, width: 16, height: 3, rx: 1.5, fill: "#f7c873" }),
      svgNode("rect", { x: 11, y: 18, width: 22, height: 2.5, rx: 1, fill: "#6cc28f" }),
      svgNode("rect", { x: 47, y: 14, width: 24, height: 4, rx: 2, fill: "#294652" }),
      svgNode("rect", { x: 47, y: 14, width: 16, height: 4, rx: 2, fill: "#6cc28f" }),
      svgNode("rect", { x: 7, y: 28, width: 68, height: 17, rx: 3, fill: "#1c333d", stroke: "#2e4e5c", "stroke-width": 1 }),
      svgNode("polyline", { points: "12,41 24,36 36,39 48,32 60,35 70,31", fill: "none", stroke: "#f7c873", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" }),
    );
  } else if (kind === "doorbell") {
    body.push(
      svgNode("rect", { x: 7, y: 7, width: 68, height: 38, rx: 4, fill: "#1a2d35", stroke: "#3a5a68", "stroke-width": 1 }),
      svgNode("circle", { cx: 41, cy: 23, r: 7, fill: "#2a4956", stroke: "#89aab6", "stroke-width": 1.2 }),
      svgNode("circle", { cx: 41, cy: 23, r: 2.5, fill: "#f7c873" }),
      svgNode("rect", { x: 26, y: 34, width: 30, height: 6, rx: 3, fill: "#b3261e" }),
    );
  }

  return svgNode("svg", {
    viewBox: "0 0 84 52",
    width: w,
    height: hgt,
    class: `page-thumb page-thumb-${size}`,
    "aria-hidden": "true",
  }, body);
}

function layoutThumbnail(layoutId) {
  const rects = [];
  if (layoutId === "full") {
    rects.push([4, 4, 36, 20]);
  } else if (layoutId === "top-bottom") {
    rects.push([4, 4, 36, 9], [4, 15, 36, 9]);
  } else if (layoutId === "columns") {
    rects.push([4, 4, 17, 20], [23, 4, 17, 20]);
  } else if (layoutId === "columns-60") {
    rects.push([4, 4, 21, 20], [27, 4, 13, 20]);
  } else {
    rects.push([4, 4, 17, 9], [23, 4, 17, 9], [4, 15, 17, 9], [23, 15, 17, 9]);
  }
  return svgNode(
    "svg",
    { viewBox: "0 0 44 28", width: 36, height: 22, "aria-hidden": "true" },
    [
      svgNode("rect", { x: 1, y: 1, width: 42, height: 26, rx: 4, fill: "none", stroke: "currentColor", "stroke-opacity": 0.3 }),
      ...rects.map(([x, y, w, h]) => svgNode("rect", { x, y, width: w, height: h, rx: 2, fill: "currentColor", "fill-opacity": 0.45 })),
    ],
  );
}

// ------------------------------------------------------------------ structured brightness editor
function brightnessMode(value) {
  if (Array.isArray(value)) return "schedule";
  if (typeof value === "string" && value.includes(".")) return "entity";
  return "fixed";
}

export function renderBrightnessEditor({ h, label, value, entityListId, onChange }) {
  const box = h("div", { class: "brightness-box" });
  let current = value;
  let mode = brightnessMode(value);
  let lastFixed = typeof value === "number" ? value : 80;
  let lastEntity = typeof value === "string" && value.includes(".") ? value : "input_number.screen_brightness";
  let lastSchedule = Array.isArray(value) && value.length
    ? cloneJson(value)
    : [{ time: "07:00", value: 100 }, { time: "22:00", value: 15 }];
  let errText = "";

  function emit(nextVal, err = "") {
    current = nextVal;
    errText = err;
    onChange(nextVal, err);
  }

  function validateSchedule(rows) {
    if (!rows.length) return "Add at least one schedule entry.";
    const seen = new Set();
    for (let i = 0; i < rows.length; i += 1) {
      const t = String(rows[i].time || "").trim();
      if (t !== "sunrise" && t !== "sunset" && !/^([01]?\d|2[0-3]):[0-5]\d$/.test(t)) {
        return `Row ${i + 1}: time must be HH:MM (24-hour), sunrise, or sunset.`;
      }
      if (seen.has(t)) return `Duplicate schedule time: ${t}`;
      seen.add(t);
      const v = Number(rows[i].value);
      if (Number.isNaN(v) || v < 0 || v > 100) return `Row ${i + 1}: brightness must be 0–100.`;
    }
    return "";
  }

  function draw() {
    const modeSelect = h(
      "select",
      {
        class: "brightness-mode",
        "aria-label": `${label} mode`,
        onchange: (e) => {
          mode = e.target.value;
          if (mode === "fixed") {
            emit(lastFixed, "");
          } else if (mode === "entity") {
            emit(lastEntity, /^[a-z_]+\.[a-z0-9_]+$/.test(lastEntity) ? "" : "Enter a valid HA entity id (domain.object).");
          } else {
            const err = validateSchedule(lastSchedule);
            emit(cloneJson(lastSchedule), err);
          }
          draw();
        },
      },
      h("option", { value: "fixed", selected: mode === "fixed" }, "Fixed %"),
      h("option", { value: "entity", selected: mode === "entity" }, "HA Entity"),
      h("option", { value: "schedule", selected: mode === "schedule" }, "Daily Schedule"),
    );

    let body;
    if (mode === "fixed") {
      const pct = typeof current === "number" ? current : lastFixed;
      const numInp = h("input", {
        type: "number",
        min: 0,
        max: 100,
        value: pct,
        class: "num-sm",
        "aria-label": `${label} percent`,
        oninput: (e) => {
          const n = Math.max(0, Math.min(100, Math.round(num(e.target.value, pct))));
          lastFixed = n;
          rangeInp.value = String(n);
          emit(n, "");
        },
      });
      const rangeInp = h("input", {
        type: "range",
        min: 0,
        max: 100,
        value: pct,
        "aria-label": `${label} slider`,
        oninput: (e) => {
          const n = Math.max(0, Math.min(100, Math.round(num(e.target.value, pct))));
          lastFixed = n;
          numInp.value = String(n);
          emit(n, "");
        },
      });
      body = h("div", { class: "brightness-fixed" }, rangeInp, numInp, h("span", { class: "muted" }, "%"));
    } else if (mode === "entity") {
      body = h("input", {
        value: typeof current === "string" ? current : lastEntity,
        list: entityListId || null,
        placeholder: "input_number.nightstand_brightness",
        "aria-label": `${label} entity`,
        oninput: (e) => {
          const v = e.target.value.trim();
          lastEntity = v;
          const ok = /^[a-z_]+\.[a-z0-9_]+$/.test(v);
          emit(v, ok ? "" : "Enter a valid HA entity id (domain.object).");
          errEl.textContent = errText;
          errEl.hidden = !errText;
        },
      });
    } else {
      const rows = Array.isArray(current) ? current : lastSchedule;
      body = h(
        "div",
        { class: "brightness-schedule" },
        ...rows.map((row, idx) =>
          h(
            "div",
            { class: "schedule-row" },
            h("input", {
              value: row.time || "",
              placeholder: "HH:MM / sunrise / sunset",
              "aria-label": `Time ${idx + 1}`,
              oninput: (e) => {
                rows[idx].time = e.target.value.trim();
                lastSchedule = cloneJson(rows);
                const err = validateSchedule(rows);
                emit(cloneJson(rows), err);
                errEl.textContent = err;
                errEl.hidden = !err;
              },
            }),
            h("input", {
              type: "number",
              min: 0,
              max: 100,
              value: row.value ?? 50,
              class: "num-sm",
              "aria-label": `Brightness ${idx + 1}`,
              oninput: (e) => {
                rows[idx].value = Math.max(0, Math.min(100, Math.round(num(e.target.value, 50))));
                lastSchedule = cloneJson(rows);
                const err = validateSchedule(rows);
                emit(cloneJson(rows), err);
                errEl.textContent = err;
                errEl.hidden = !err;
              },
            }),
            h("span", { class: "muted" }, "%"),
            h(
              "button",
              {
                type: "button",
                class: "quiet",
                disabled: rows.length <= 1,
                onclick: () => {
                  rows.splice(idx, 1);
                  lastSchedule = cloneJson(rows);
                  const err = validateSchedule(rows);
                  emit(cloneJson(rows), err);
                  draw();
                },
              },
              "×",
            ),
          ),
        ),
        h(
          "button",
          {
            type: "button",
            class: "btn-sm",
            onclick: () => {
              rows.push({ time: "18:00", value: 50 });
              lastSchedule = cloneJson(rows);
              const err = validateSchedule(rows);
              emit(cloneJson(rows), err);
              draw();
            },
          },
          "+ Add time",
        ),
      );
    }

    const errEl = h("p", { class: "signin-err", hidden: !errText }, errText);
    box.replaceChildren(
      h("div", { class: "brightness-head" }, h("span", { class: "field-label" }, label), modeSelect),
      body,
      errEl,
    );
  }

  draw();
  return box;
}

// ------------------------------------------------------------------ Embedded Screen Designer
export function mountScreenDesigner({
  h,
  api,
  toast,
  ask,
  container,
  screenId,
  getScreenId = null,
  doc,
  saved = null,
  haEntities = [],
  onChange = () => {},
  onErrorChange = () => {},
  live = null,
  device = null,
}) {
  const root = h("div", { class: "designer-root" });
  // What the screen can do (/api/devices' caps, ui/caps.js): options it can't are hidden; none given, all show.
  const capDev = device || {};
  // The page types it can draw: a doorbell page needs `screen.doorbell`, a dashboard `screen.data`.
  const TYPE_CAP = { doorbell: "screen.doorbell", data: "screen.data" };
  const typeShown = (type) => !TYPE_CAP[type] || capShown(capDev, TYPE_CAP[type]);
  const presetsShown = () => PAGE_PRESETS.filter((p) => typeShown(p.type));
  // The board the preview draws as (previewBoard), and the size the screen itself said, when it differs.
  const reportedSize = () => {
    const e = capDev.caps && capDev.caps["screen.size"];
    return e && e.state === "yes" && e.value ? e.value : null;
  };
  const drawAs = () => previewBoard(doc.board, reportedSize());
  const activeScreenId = () => (typeof getScreenId === "function" ? getScreenId() : screenId) || "preview";
  container.replaceChildren(root);

  let selectedId = doc.pages?.length ? (doc.default_page || doc.pages[0].id) : "screensaver";
  let pickerOpen = false;
  let typeChangeOpen = false;
  let advancedJsonOpen = false;
  let dataJsonError = "";
  let wasmBroken = "";
  let previewSeq = 0;
  let previewTimer = null;
  let destroyed = false;
  let dragIndex = -1;
  let lastMessages = [];    // what the preview last drew
  let openItem = -1;        // the button (row) whose editor is open on the selected page, -1 for none
  let itemDrag = -1;
  let undoRemoved = null;   // the data rows (and alert rules) the last Remove took out, until the next change
  let previewError = null;  // { page, section } the last preview error named, if it named one

  // Collapsed data sections, by the section itself (so a move or a removal keeps it right), kept in the browser per
  // screen as { pageId: [section index, ...] }.
  const collapsed = new WeakSet();
  const collapseKey = () => `homespeak.screen-collapsed.${activeScreenId()}`;
  try {
    const kept = JSON.parse(globalThis.localStorage?.getItem(collapseKey()) || "{}");
    for (const pg of doc.pages || []) {
      for (const i of Array.isArray(kept[pg.id]) ? kept[pg.id] : []) {
        if (pg.type === "data" && pg.sections?.[i]) collapsed.add(pg.sections[i]);
      }
    }
  } catch { /* nothing kept, or no storage */ }
  function keepCollapsed() {
    const out = {};
    for (const pg of doc.pages || []) {
      const idx = (pg.type === "data" ? pg.sections || [] : []).flatMap((sec, i) => (collapsed.has(sec) ? [i] : []));
      if (idx.length) out[pg.id] = idx;
    }
    try { globalThis.localStorage?.setItem(collapseKey(), JSON.stringify(out)); } catch { /* storage full or off */ }
  }

  // The unsaved and error marks on the data section headers, updated in place as things change.
  function markSections() {
    const pg = currentPage();
    if (!pg || pg.type !== "data") return;
    const pageAt = (doc.pages || []).indexOf(pg);
    for (const head of root.querySelectorAll("[data-sec-idx]")) {
      const i = Number(head.getAttribute("data-sec-idx"));
      const sec = pg.sections?.[i];
      if (!sec) continue;
      const unsaved = head.querySelector("[data-mark-unsaved]");
      const error = head.querySelector("[data-mark-error]");
      if (unsaved) unsaved.hidden = !sectionChanged(saved, pg.id, i, sec);
      if (error) error.hidden = !(previewError && previewError.page === pageAt && previewError.section === i);
    }
  }

  function setDataJsonError(msg) {
    dataJsonError = msg || "";
    onErrorChange(dataJsonError);
  }

  // Build reusable <datalist> elements for HA entity autocomplete (filtered by domain where helpful).
  const listPrefix = `hs-ent-${Math.random().toString(36).slice(2, 8)}`;
  const lists = {
    all: `${listPrefix}-all`,
    nav: `${listPrefix}-nav`,
    climate: `${listPrefix}-climate`,
    camera: `${listPrefix}-camera`,
    doorbell: `${listPrefix}-doorbell`,
    sensor: `${listPrefix}-sensor`,
  };

  // The icons a subset-font screen draws (the CrowPanel 7.0, caps `screen.icons`, #159): the icon fields offer only
  // those and say at once when one isn't, instead of only at save. Loaded once, when such a screen is open.
  const iconList = `${listPrefix}-icons`;
  let subsetIcons = null;
  let subsetLoading = false;
  const subsetScreen = () => iconSet(capDev, doc.board) === "subset";
  function loadSubsetIcons() {
    if (subsetIcons || subsetLoading || !subsetScreen() || typeof api !== "function") return;
    subsetLoading = true;
    Promise.resolve(api("GET", "api/screen-icons/subset"))
      .then((r) => { subsetIcons = new Set((r && r.icons) || []); if (!destroyed) draw(); })
      .catch(() => { subsetLoading = false; });
  }

  /** An icon field: [input, note]. `set` takes the trimmed text ("" clears it). */
  function iconField({ id, value, placeholder, cls, set }) {
    const subset = subsetScreen();
    if (subset) loadSubsetIcons();
    const note = h("p", { class: "hint warn", role: "status" });
    const check = (v) => {
      const miss = subset && iconMissing(v, subsetIcons);
      note.textContent = miss ? `This screen can't draw ${v}: it has a smaller icon set, so pick one from the list.` : "";
      note.hidden = !miss;
    };
    const input = h("input", {
      id,
      class: cls,
      value,
      spellcheck: "false",
      placeholder,
      list: subset ? iconList : undefined,
      oninput: (e) => { const v = e.target.value.trim(); set(v); check(v); notifyDirty(); },
    });
    check(value);
    return [input, note];
  }

  function buildDatalists() {
    const mk = (id, rows) =>
      h(
        "datalist",
        { id },
        ...rows.map((r) => h("option", { value: r.value }, r.label || "")),
      );
    const allRows = haEntities.map((e) => ({ value: e.entity_id, label: e.name || e.entity_id }));
    const navRows = [
      ...(doc.pages || []).map((p) => ({ value: `navigate.${p.id}`, label: `Page: ${p.title || p.id}` })),
      ...allRows,
    ];
    return h(
      "div",
      { hidden: true },
      mk(lists.all, allRows),
      mk(lists.nav, navRows),
      mk(lists.climate, allRows.filter((e) => e.value.startsWith("climate."))),
      mk(lists.camera, allRows.filter((e) => e.value.startsWith("camera."))),
      mk(lists.doorbell, allRows.filter((e) => e.value.startsWith("binary_sensor.") || e.value.startsWith("event."))),
      mk(lists.sensor, allRows.filter((e) => e.value.startsWith("sensor.") || e.value.startsWith("binary_sensor."))),
      subsetIcons ? mk(iconList, [...subsetIcons].map((value) => ({ value }))) : null,
    );
  }

  function currentPage() {
    if (selectedId === "screensaver") return null;
    return (doc.pages || []).find((p) => p.id === selectedId) || null;
  }

  function notifyDirty() {
    if (undoRemoved) {
      undoRemoved = null;
      const bar = root.querySelector(".undo-bar");
      if (bar) bar.hidden = true;
    }
    const groups = cleanPageGroups(doc);
    if (groups.length) doc.page_groups = groups;
    else delete doc.page_groups;
    onErrorChange(dataJsonError);
    const jsonBox = root.querySelector("[data-sections-json]");
    const pg = currentPage();
    if (jsonBox && pg && pg.type === "data" && typeof document !== "undefined" && document.activeElement !== jsonBox) {
      jsonBox.value = JSON.stringify(pg.sections || [], null, 2);
    }
    onChange();
    markSections();
    schedulePreview();
  }

  function schedulePreview(immediate = false) {
    clearTimeout(previewTimer);
    if (destroyed) return;
    previewTimer = setTimeout(() => {
      runPreview();
    }, immediate ? 0 : 280);
  }

  async function runPreview() {
    if (destroyed || !root.isConnected) return;
    const canvas = root.querySelector("[data-preview-canvas]");
    const cmdPre = root.querySelector("[data-preview-cmds]");
    const errBox = root.querySelector("[data-preview-err]");
    const boardMeta = root.querySelector("[data-preview-board]");
    if (!canvas || !cmdPre) return;

    const boardInfo = BOARDS.find((b) => b.id === drawAs()) || BOARDS[0];
    if (boardMeta) {
      boardMeta.textContent = boardInfo.label;
    }

    if (dataJsonError) {
      if (errBox) { errBox.textContent = dataJsonError; errBox.hidden = false; }
      return;
    }

    const seq = ++previewSeq;

    if (errBox) errBox.hidden = true;

    const targetPage = selectedId === "screensaver"
      ? "screensaver"
      : (currentPage()?.id || doc.default_page || doc.pages?.[0]?.id || "screensaver");

    let res;
    try {
      res = await api("POST", `api/screens/${encodeURIComponent(activeScreenId())}/preview`, {
        page: targetPage,
        doc,
      });
    } catch (e) {
      if (destroyed || !root.isConnected || seq !== previewSeq) return;
      if (errBox) { errBox.textContent = e.message; errBox.hidden = false; }
      cmdPre.textContent = "";
      previewError = sectionInError(e.message);
      markSections();
      return;
    }
    if (destroyed || !root.isConnected || seq !== previewSeq) return;

    lastMessages = res.messages || [];
    if (previewError) { previewError = null; markSections(); }
    cmdPre.textContent = lastMessages.join("\n");

    if (wasmBroken) {
      if (errBox) { errBox.textContent = wasmBroken; errBox.hidden = false; }
      canvas.hidden = true;
      return;
    }

    try {
      const screen = await getScreen(drawAs());
      if (destroyed || !root.isConnected || seq !== previewSeq) return;
      screen.reset().feed(res.messages || []).draw(canvas);
      canvas.hidden = false;
    } catch (e) {
      wasmBroken = `The preview couldn't start (${e.message}). What the screen is sent is under For troubleshooting.`;
      if (errBox) { errBox.textContent = wasmBroken; errBox.hidden = false; }
      canvas.hidden = true;
    }
  }

  // ------------------------------------------------------------------ page editors
  // The clock (the screensaver): 12- or 24-hour and a date style, as examples; a typed format stays possible.
  function renderScreensaverEditor() {
    const enabled = doc.screensaver?.enabled !== false;
    const TIMES = [["%-I:%M %p", "10:58 PM"], ["%H:%M", "22:58"]];
    const DATES = [["%A, %B %-d", "Monday, December 30"], ["%a %-d %b", "Mon 30 Dec"], ["%-m/%-d", "12/30"]];
    const timeNow = doc.time_format || "%H:%M";
    const dateNow = doc.date_format || "%a %-d %b";
    const timeKnown = TIMES.some(([v]) => v === timeNow);
    const dateKnown = DATES.some(([v]) => v === dateNow);
    let customDate = !dateKnown;
    const dateInput = h("input", {
      id: "clock-date-custom",
      value: dateNow,
      spellcheck: "false",
      placeholder: "%a %-d %b or EEEE, MMM dd",
      hidden: !customDate,
      oninput: (e) => { doc.date_format = e.target.value; notifyDirty(); },
    });
    const dateSel = h(
      "select",
      {
        id: "clock-date",
        class: "field-narrow",
        onchange: (e) => {
          customDate = e.target.value === "custom";
          dateInput.hidden = !customDate;
          if (!customDate) {
            doc.date_format = e.target.value;
            dateInput.value = doc.date_format;
            notifyDirty();
          }
        },
      },
      ...DATES.map(([v, l]) => h("option", { value: v, selected: v === dateNow }, l)),
      h("option", { value: "custom", selected: !dateKnown }, "Custom format…"),
    );
    return h(
      "div",
      { class: "editor-card" },
      h("h3", {}, "Clock"),
      h("p", { class: "hint" }, "Shown when nobody has touched the screen for a while, with the weather."),
      h(
        "label",
        { class: "check" },
        h("input", {
          type: "checkbox",
          checked: enabled,
          onchange: (e) => {
            doc.screensaver = { ...(doc.screensaver || {}), enabled: e.target.checked };
            notifyDirty();
            draw();
          },
        }),
        "Show the clock when idle",
      ),
      h("p", { class: "hint" }, "Off: the screen dims on its first page instead."),
      enabled ? renderPhotoChoice() : null,
      h("div", { class: "field-label" }, "Time"),
      h(
        "div",
        { class: "seg", role: "group", "aria-label": "Time" },
        ...TIMES.map(([v, l]) => h("button", {
          type: "button",
          class: v === timeNow ? "on" : "",
          "aria-pressed": v === timeNow ? "true" : "false",
          onclick: () => { doc.time_format = v; notifyDirty(); draw(); },
        }, l)),
        timeKnown ? null : h("button", { type: "button", class: "on", "aria-pressed": "true", disabled: true }, `Custom (${timeNow})`),
      ),
      h("label", { for: "clock-date" }, "Date"),
      dateSel,
      dateInput,
      h("p", { class: "hint" }, "A custom format takes strftime (%a %-d %b) or patterns like EEEE, MMM dd."),
    );
  }

  // When idle: the clock, or family photos from the source chosen under Settings, Photos (screensaver.kind).
  const PHOTO_DEFAULTS = () => ({ after: 120, every: 60, hours: { start: "07:00", end: "22:00" },
    overlay: ["time", "date", "weather", "photo_date", "place"], transition: "dip", weather: "" });
  const OVERLAY = [["time", "Time"], ["date", "Date"], ["weather", "Weather"], ["photo_date", "When the photo was taken"],
    ["place", "Where it was taken"]];
  function renderPhotoChoice() {
    const saver = doc.screensaver || (doc.screensaver = { enabled: true });
    const kind = saver.kind === "photos" ? "photos" : "clock";
    const setKind = (k) => {
      saver.kind = k;
      if (k === "photos" && !saver.photos) saver.photos = PHOTO_DEFAULTS();
      notifyDirty();
      draw();
    };
    if (!capShown(capDev, "screen.photo")) {
      // Hidden on a screen that can't show photos; a photo setting it already has is kept, said so, with Remove.
      return kind === "photos" ? keptNote({ h, dev: capDev, name: "screen.photo", what: "Photos when idle",
        instead: "shows the clock", onRemove: () => setKind("clock") }) : null;
    }
    const box = h("div", {},
      h("div", { class: "field-label" }, "Show"),
      h("div", { class: "seg", role: "group", "aria-label": "When idle show" },
        ...[["clock", "Clock"], ["photos", "Photos"]].map(([k, l]) => h("button", {
          type: "button", class: k === kind ? "on" : "", "aria-pressed": k === kind ? "true" : "false",
          onclick: () => setKind(k) }, l))),
      unconfirmedNote({ h, dev: capDev, name: "screen.photo" }));
    if (kind !== "photos") return box;
    const ph = saver.photos || (saver.photos = PHOTO_DEFAULTS());
    const set = (k, v) => { ph[k] = v; notifyDirty(); };
    const EVERY = [[30, "30 seconds"], [60, "1 minute"], [120, "2 minutes"], [300, "5 minutes"], [600, "10 minutes"]];
    box.append(
      h("p", { class: "hint" }, "Photos from the albums chosen under Settings, Photos, while the screen is idle in the photo hours; the clock at other times. A tap goes back to the screen's pages, and a voice reply shows over them."),
      h("label", { for: "photos-after" }, "Start after (minutes idle)"),
      h("input", { id: "photos-after", type: "number", min: 0, max: 600, class: "field-narrow", value: String(Math.round((ph.after ?? 120) / 60)),
        oninput: (e) => set("after", Math.max(0, Math.round(Number(e.target.value || 0) * 60))) }),
      h("label", { for: "photos-every" }, "Change every"),
      h("select", { id: "photos-every", class: "field-narrow", onchange: (e) => set("every", Number(e.target.value)) },
        ...EVERY.map(([v, l]) => h("option", { value: String(v), selected: v === (ph.every ?? 60) }, l)),
        EVERY.some(([v]) => v === ph.every) ? null : h("option", { value: String(ph.every), selected: true }, `${ph.every} seconds`)),
      h("div", { class: "field-label" }, "Show photos between"),
      h("div", { class: "key-row" },
        h("input", { type: "time", "aria-label": "Photos from", value: ph.hours?.start || "07:00",
          onchange: (e) => set("hours", { ...(ph.hours || {}), start: e.target.value }) }),
        h("span", {}, "and"),
        h("input", { type: "time", "aria-label": "Photos until", value: ph.hours?.end || "22:00",
          onchange: (e) => set("hours", { ...(ph.hours || {}), end: e.target.value }) })),
      h("div", { class: "field-label" }, "On the photo"),
      ...OVERLAY.map(([k, l]) => h("label", { class: "check" },
        h("input", { type: "checkbox", checked: (ph.overlay || []).includes(k), onchange: (e) => {
          const now = new Set(ph.overlay || []);
          if (e.target.checked) now.add(k); else now.delete(k);
          set("overlay", OVERLAY.map(([o]) => o).filter((o) => now.has(o)));
        } }), l)),
      h("label", { for: "photos-weather" }, "Weather from"),
      h("input", { id: "photos-weather", value: ph.weather || "", spellcheck: "false", placeholder: "weather.home (empty: the first weather entity)",
        oninput: (e) => set("weather", e.target.value.trim()) }),
      h("label", { for: "photos-transition" }, "Between photos"),
      h("select", { id: "photos-transition", class: "field-narrow", onchange: (e) => set("transition", e.target.value) },
        ...[["dip", "Dim and back up"], ["fade", "Cross-fade (if smooth on this screen)"], ["cut", "Straight swap"]]
          .map(([v, l]) => h("option", { value: v, selected: v === (ph.transition || "dip") }, l))),
    );
    return box;
  }

  const MUTE_ENTITY = "input_button.mic_mute";
  const haName = (entity) => haEntities.find((e) => e.entity_id === entity)?.name || "";
  const pageById = (id) => (doc.pages || []).find((p) => p.id === id) || null;

  // What a button is called on the screen and what a tap on it does, in words.
  function itemName(it) {
    if (it.entity === "delete") return "Gap";
    if (it.name) return it.name;
    if (it.action === "mute") return "Mute";
    if (String(it.entity).startsWith("navigate.")) return titleOf(pageById(it.entity.slice(9))) || it.entity.slice(9);
    return haName(it.entity) || String(it.entity || "").split(".").slice(1).join(".") || "New button";
  }

  function itemDoes(it) {
    const entity = String(it.entity || "");
    if (entity === "delete") return "An empty space";
    if (it.action === "mute") return "Mutes this device's microphone";
    if (entity.startsWith("navigate.")) {
      const target = pageById(entity.slice(9));
      return target ? `Opens the ${titleOf(target)} page` : `Opens a page that isn't there (${entity.slice(9)})`;
    }
    if (!entity) return "Not set up yet";
    const what = haName(entity) || entity;
    const domain = domainOf(entity);
    if (["light", "switch", "fan", "input_boolean"].includes(domain)) return `Turns ${what} on and off`;
    if (domain === "cover") return `Opens and closes ${what}`;
    if (["scene", "script", "button", "input_button"].includes(domain)) return `Runs ${what}`;
    if (domain === "lock") return `Shows ${what} (locked or not)`;
    return `Shows ${what}`;
  }

  function tapKind(it) {
    if (it.action === "mute") return "mute";
    return String(it.entity || "").startsWith("navigate.") ? "page" : "toggle";
  }

  function renderItemEditor(pg, it, idx) {
    if (it.entity === "delete") {
      return h("div", { class: "btn-edit" },
        h("p", { class: "hint" }, "Keeps a space empty, so the buttons after it move along by one."),
        itemActions(pg, idx));
    }
    const kind = tapKind(it);
    const targets = (doc.pages || []).filter((p) => p.id !== pg.id && p.type !== "doorbell");
    const setKind = (next) => {
      if (next === kind) return;
      delete it.action;
      if (next === "page") {
        it.entity = targets[0] ? `navigate.${targets[0].id}` : "";
      } else if (next === "mute") {
        it.action = "mute";
        it.entity = MUTE_ENTITY;
      } else {
        it.entity = "";
      }
      notifyDirty();
      draw();
    };
    const fieldId = `item-${idx}`;
    let control;
    if (kind === "page") {
      control = [
        h("label", { for: `${fieldId}-page` }, "Page"),
        targets.length
          ? h("select", {
              id: `${fieldId}-page`,
              onchange: (e) => { it.entity = `navigate.${e.target.value}`; notifyDirty(); draw(); },
            },
            ...(targets.some((p) => it.entity === `navigate.${p.id}`) ? [] : [h("option", { value: "", selected: true }, "Pick a page")]),
            ...targets.map((p) => h("option", { value: p.id, selected: it.entity === `navigate.${p.id}` },
              `${titleOf(p)}${p.hidden ? " (opened from a button)" : ""}`)))
          : h("p", { class: "hint" }, "There's no other page to open yet. Add one first."),
      ];
    } else if (kind === "toggle") {
      control = [
        h("label", { for: `${fieldId}-entity` }, "What it controls"),
        h("input", {
          id: `${fieldId}-entity`,
          value: it.entity || "",
          list: lists.all,
          spellcheck: "false",
          placeholder: "Search by name, or type light.lamp",
          oninput: (e) => {
            it.entity = e.target.value.trim();
            const row = root.querySelector(`[data-item-row="${idx}"]`);
            if (row) {
              const name = row.querySelector("[data-item-name]");
              const does = row.querySelector("[data-item-does]");
              if (name) name.textContent = itemName(it);
              if (does) does.textContent = itemDoes(it);
            }
            notifyDirty();
          },
        }),
        h("p", { class: "hint" }, "A light, switch, fan, blind, scene or sensor from Home Assistant."),
      ];
    } else {
      control = [h("p", { class: "hint" }, "A tap mutes or unmutes this device's microphone, as the button on the nightstand does.")];
    }
    return h(
      "div",
      { class: "btn-edit" },
      h("label", { for: `${fieldId}-tap` }, "When tapped"),
      h("select", { id: `${fieldId}-tap`, onchange: (e) => setKind(e.target.value) },
        h("option", { value: "toggle", selected: kind === "toggle" }, "Turn something on and off"),
        h("option", { value: "page", selected: kind === "page" }, "Open a page"),
        h("option", { value: "mute", selected: kind === "mute" }, "Mute this device's microphone")),
      ...control,
      h(
        "div",
        { class: "row" },
        h("div", {},
          h("label", { for: `${fieldId}-label` }, "Label"),
          h("input", {
            id: `${fieldId}-label`,
            value: it.name || "",
            placeholder: itemName({ ...it, name: "" }),
            oninput: (e) => {
              it.name = e.target.value;
              if (!it.name) delete it.name;
              const name = root.querySelector(`[data-item-row="${idx}"] [data-item-name]`);
              if (name) name.textContent = itemName(it);
              notifyDirty();
            },
          })),
        h("div", {},
          h("label", { for: `${fieldId}-icon` }, "Icon"),
          ...iconField({
            id: `${fieldId}-icon`,
            value: it.icon || "",
            placeholder: "Automatic",
            set: (v) => { if (v) it.icon = v; else delete it.icon; },
          }),
          h("p", { class: "hint" }, "Automatic picks one from what it controls; or an mdi: name, like mdi:lamp.")),
      ),
      itemActions(pg, idx),
    );
  }

  function itemActions(pg, idx) {
    const move = (to) => {
      const [moved] = pg.items.splice(idx, 1);
      pg.items.splice(to, 0, moved);
      openItem = to;
      notifyDirty();
      draw();
    };
    return h(
      "div",
      { class: "btn-edit-actions" },
      h("button", { type: "button", class: "btn-sm quiet", disabled: idx === 0, onclick: () => move(idx - 1) }, "Move up"),
      h("button", { type: "button", class: "btn-sm quiet", disabled: idx === pg.items.length - 1, onclick: () => move(idx + 1) }, "Move down"),
      h("button", {
        type: "button",
        class: "btn-sm",
        onclick: () => {
          pg.items.splice(idx + 1, 0, cloneJson(pg.items[idx]));
          openItem = idx + 1;
          notifyDirty();
          draw();
        },
      }, "Duplicate"),
      h("button", {
        type: "button",
        class: "btn-sm danger",
        onclick: () => {
          pg.items.splice(idx, 1);
          openItem = -1;
          notifyDirty();
          draw();
        },
      }, "Remove"),
    );
  }

  // The page's buttons (or rows) as a list of what each does; one opens at a time to edit. Drag to reorder.
  function renderItemsEditor(pg) {
    pg.items = pg.items || [];
    const grid = pg.type === "grid";
    const rows = pg.items.map((it, idx) => {
      const open = openItem === idx;
      const gap = it.entity === "delete";
      return h(
        "div",
        {
          class: "btn-item" + (open ? " open" : "") + (gap ? " gap" : ""),
          draggable: "true",
          ondragstart: (e) => { itemDrag = idx; if (e.dataTransfer) e.dataTransfer.effectAllowed = "move"; },
          ondragover: (e) => { e.preventDefault(); if (e.dataTransfer) e.dataTransfer.dropEffect = "move"; },
          ondrop: (e) => {
            e.preventDefault();
            if (itemDrag < 0 || itemDrag === idx) return;
            const [moved] = pg.items.splice(itemDrag, 1);
            pg.items.splice(idx, 0, moved);
            if (openItem === itemDrag) openItem = idx;
            itemDrag = -1;
            notifyDirty();
            draw();
          },
        },
        h(
          "button",
          {
            type: "button",
            class: "btn-row",
            "data-item-row": String(idx),
            "aria-expanded": open ? "true" : "false",
            onclick: () => { openItem = open ? -1 : idx; draw(); },
          },
          h("span", { class: "handle", "aria-hidden": "true" }, "⋮⋮"),
          h("span", { class: "btn-row-text" },
            h("strong", { "data-item-name": "1" }, itemName(it)),
            h("span", { class: "hint", "data-item-does": "1" }, itemDoes(it))),
          h("span", { class: "chev", "aria-hidden": "true" }),
        ),
        open ? renderItemEditor(pg, it, idx) : null,
      );
    });
    return h(
      "div",
      { class: "sub-section" },
      h("h4", {}, grid ? "Buttons" : "Rows"),
      h("p", { class: "hint" }, pg.items.length > 1 ? "Click one to change it; drag to reorder. Clicking a button in the preview opens it too." : "Click one to change it."),
      rows.length ? h("div", { class: "btn-list" }, ...rows) : h("p", { class: "hint" }, "None yet."),
      h(
        "div",
        { class: "add-row" },
        h("button", {
          type: "button",
          class: "btn-sm",
          onclick: () => {
            pg.items.push({ entity: "" });
            openItem = pg.items.length - 1;
            notifyDirty();
            draw();
          },
        }, grid ? "Add a button" : "Add a row"),
        grid
          ? h("button", {
              type: "button",
              class: "btn-sm quiet",
              onclick: () => {
                pg.items.push({ entity: "delete" });
                notifyDirty();
                draw();
              },
            }, "Leave a gap")
          : null,
      ),
    );
  }

  function renderThermoEditor(pg) {
    pg.modes = Array.isArray(pg.modes) ? pg.modes : [];
    const customModes = pg.modes.filter((m) => !HVAC_MODES.includes(m));
    const MODE_NAMES = { off: "Off", heat: "Heat", cool: "Cool", heat_cool: "Heat and cool", auto: "Auto", dry: "Dry",
      fan_only: "Fan only" };
    return h(
      "div",
      { class: "sub-section" },
      h("label", {}, "Thermostat"),
      h("input", {
        value: pg.entity || "",
        list: lists.climate,
        placeholder: "climate.bedroom",
        oninput: (e) => {
          pg.entity = e.target.value.trim();
          notifyDirty();
        },
      }),
      h("div", { class: "field-label" }, "Modes on the screen"),
      h(
        "div",
        { class: "modes" },
        ...HVAC_MODES.map((m) => h(
          "label",
          { class: "check" },
          h("input", {
            type: "checkbox",
            checked: pg.modes.includes(m),
            onchange: (e) => {
              if (e.target.checked) pg.modes = [...pg.modes.filter((x) => x !== m), m];
              else pg.modes = pg.modes.filter((x) => x !== m);
              notifyDirty();
            },
          }),
          MODE_NAMES[m],
        )),
      ),
      h("p", { class: "hint" }, "Only the modes your thermostat supports are worth ticking."),
      renderThermoNav(pg),
      h(
        "details",
        { class: "advanced-box", open: customModes.length > 0 },
        h("summary", {}, "Other modes"),
        h("label", {}, "Modes your thermostat has beyond these (comma separated)"),
        h("input", {
          value: customModes.join(", "),
          placeholder: "e.g. eco",
          oninput: (e) => {
            const extras = e.target.value.split(",").map((x) => x.trim()).filter(Boolean);
            const standard = pg.modes.filter((m) => HVAC_MODES.includes(m));
            pg.modes = [...standard, ...extras.filter((x) => !standard.includes(x))];
            notifyDirty();
          },
        }),
      ),
    );
  }

  // A thermostat page's own button to another page (`nav`), the right-hand button of a hidden page.
  function renderThermoNav(pg) {
    if (pageGroupOf(doc, pg.id)) {
      return h("p", { class: "hint" }, "Its top-right arrow goes to the next page of its swipe group (see How you get here).");
    }
    const targets = (doc.pages || []).filter((p) => p.id !== pg.id && p.type !== "doorbell");
    const current = String(pg.nav?.entity || "").startsWith("navigate.") ? pg.nav.entity.slice(9) : "";
    const known = targets.some((p) => p.id === current);
    return h(
      "div",
      {},
      h("label", { for: "thermo-nav-page" }, "Button to another page"),
      h("select", {
        id: "thermo-nav-page",
        onchange: (e) => {
          if (e.target.value) pg.nav = { ...(pg.nav || {}), entity: `navigate.${e.target.value}` };
          else delete pg.nav;
          notifyDirty();
          draw();
        },
      },
      h("option", { value: "", selected: !current }, "None"),
      ...(current && !known ? [h("option", { value: current, selected: true }, `${current} (not a page here)`)] : []),
      ...targets.map((p) => h("option", { value: p.id, selected: p.id === current },
        `${titleOf(p)}${p.hidden ? " (opened from a button)" : ""}`))),
      current
        ? [
            h("label", { for: "thermo-nav-icon" }, "Its icon"),
            ...iconField({
              id: "thermo-nav-icon",
              cls: "field-narrow",
              value: pg.nav.icon || "",
              placeholder: "Automatic (mdi:arrow-right-bold)",
              set: (v) => { if (v) pg.nav.icon = v; else delete pg.nav.icon; },
            }),
          ]
        : null,
      h("p", { class: "hint" }, pg.hidden
        ? "Shown at the top right of the page."
        : "Not shown while this page is in the swipe (it shows its arrows there): set How you get here to From a button only."),
    );
  }

  function renderDoorbellEditor(pg) {
    const popupMode = pg.popup || "always";
    return h(
      "div",
      { class: "sub-section" },
      h(
        "div",
        { class: "row" },
        h(
          "div",
          {},
          h("label", {}, "Doorbell trigger entity"),
          h("input", {
            value: pg.doorbell || "",
            list: lists.doorbell,
            placeholder: "binary_sensor.doorbell",
            oninput: (e) => {
              pg.doorbell = e.target.value.trim();
              notifyDirty();
            },
          }),
        ),
        h(
          "div",
          {},
          h("label", {}, "Camera entity"),
          h("input", {
            value: pg.camera || "",
            list: lists.camera,
            placeholder: "camera.front_door",
            oninput: (e) => {
              pg.camera = e.target.value.trim();
              notifyDirty();
            },
          }),
        ),
      ),
      h(
        "div",
        { class: "row" },
        h(
          "div",
          {},
          h("label", {}, "Popup behavior"),
          h(
            "select",
            {
              onchange: (e) => {
                pg.popup = e.target.value;
                if (pg.popup === "quietHours") {
                  if (!pg.quiet_start) pg.quiet_start = "22:00";
                  if (!pg.quiet_end) pg.quiet_end = "07:00";
                } else {
                  delete pg.quiet_start;
                  delete pg.quiet_end;
                }
                notifyDirty();
                draw();
              },
            },
            h("option", { value: "always", selected: popupMode === "always" }, "Always pop up"),
            h("option", { value: "quietHours", selected: popupMode === "quietHours" }, "Respect quiet hours"),
            h("option", { value: "never", selected: popupMode === "never" }, "Never auto-popup"),
          ),
        ),
        h(
          "div",
          {},
          h("label", {}, "Timeout (seconds; 0 = tap to dismiss)"),
          h("input", {
            type: "number",
            min: 0,
            max: 600,
            value: pg.timeout ?? 30,
            oninput: (e) => {
              pg.timeout = Math.max(0, Math.min(600, Math.round(num(e.target.value, 30))));
              notifyDirty();
            },
          }),
        ),
      ),
      popupMode === "quietHours"
        ? h(
            "div",
            { class: "row" },
            h(
              "div",
              {},
              h("label", {}, "Quiet from (24-hour HH:MM)"),
              h("input", {
                value: pg.quiet_start || "22:00",
                placeholder: "22:00",
                oninput: (e) => {
                  pg.quiet_start = e.target.value.trim();
                  notifyDirty();
                },
              }),
            ),
            h(
              "div",
              {},
              h("label", {}, "Quiet until (24-hour HH:MM)"),
              h("input", {
                value: pg.quiet_end || "07:00",
                placeholder: "07:00",
                oninput: (e) => {
                  pg.quiet_end = e.target.value.trim();
                  notifyDirty();
                },
              }),
            ),
          )
        : null,
      h("p", { class: "hint" }, "During quiet hours, real doorbell rings will not wake the screen. A manual Test ring always displays."),
    );
  }

  function renderThresholdsRow(row) {
    const th = row.thresholds || {};
    const updateTh = (key, val) => {
      const next = { ...(row.thresholds || {}) };
      if (val === undefined || val === "") delete next[key];
      else next[key] = val;
      if (Object.keys(next).length) row.thresholds = next;
      else delete row.thresholds;
      notifyDirty();
    };
    return h(
      "div",
      { class: "thresholds-row" },
      h("span", { class: "hint" }, "Thresholds:"),
      h("input", {
        type: "number",
        step: "any",
        value: th.warning ?? "",
        placeholder: "warn",
        "aria-label": "Warning threshold",
        oninput: (e) => updateTh("warning", optNum(e.target.value)),
      }),
      h("input", {
        type: "number",
        step: "any",
        value: th.serious ?? "",
        placeholder: "serious",
        "aria-label": "Serious threshold",
        oninput: (e) => updateTh("serious", optNum(e.target.value)),
      }),
      h("input", {
        type: "number",
        step: "any",
        value: th.critical ?? "",
        placeholder: "critical",
        "aria-label": "Critical threshold",
        oninput: (e) => updateTh("critical", optNum(e.target.value)),
      }),
      h(
        "label",
        { class: "check compact" },
        h("input", {
          type: "checkbox",
          checked: !!th.below,
          onchange: (e) => updateTh("below", e.target.checked ? true : undefined),
        }),
        "Below",
      ),
    );
  }

  const rowLabel = (row) => row.name || row.entity || "New row";

  // Takes `row` (the object, not its index) out of a data section; a bar under the section names it, with Undo.
  // When the same entity shows elsewhere on the screen (an alert rule, a row in another section), offers to take
  // those out too: otherwise the line the person removed still shows in the preview and on the screen.
  async function removeRow(sec, row) {
    const at = sec.entities.indexOf(row);
    if (at < 0) return;
    sec.entities.splice(at, 1);
    const label = rowLabel(row);
    const removed = [{ list: sec.entities, item: row, at }];
    notifyDirty();
    undoRemoved = { sec, removed, text: `Removed ${label}.` };
    draw();
    const uses = otherEntityUses(doc, row.entity);
    if (!uses.length) return;
    const yes = await ask({
      title: `${label} is also on other parts of this screen`,
      text: `It still shows here after removing the row. Remove ${uses.length === 1 ? "it" : "these"} too?`,
      items: uses.map((u) => u.where),
      ok: uses.length === 1 ? "Remove it too" : `Remove all ${uses.length}`,
      danger: true,
    });
    // only if nothing changed while the question was open (the row is still out, the bar still this one)
    if (!yes || destroyed || !undoRemoved || undoRemoved.removed !== removed) return;
    for (const u of uses) {
      const i = u.list.indexOf(u.item);
      if (i < 0) continue;
      u.list.splice(i, 1);
      removed.push({ list: u.list, item: u.item, at: i });
    }
    notifyDirty();
    undoRemoved = { sec, removed, text: `Removed ${label} and ${removed.length - 1} more.` };
    draw();
  }

  function undoRemove() {
    if (!undoRemoved) return;
    const { removed } = undoRemoved;
    for (const r of [...removed].reverse()) r.list.splice(Math.min(r.at, r.list.length), 0, r.item);
    notifyDirty();
    draw();
  }

  function renderSectionCard(pg, sec, idx) {
    const kind = sec.type || "stats";

    let body;
    if (kind === "trend") {
      body = h(
        "div",
        { class: "row" },
        h(
          "div",
          {},
          h("label", {}, "Trend entity"),
          h("input", {
            value: sec.entity || "",
            list: lists.sensor,
            placeholder: "sensor.power_usage",
            oninput: (e) => {
              sec.entity = e.target.value.trim();
              notifyDirty();
            },
          }),
        ),
        h(
          "div",
          {},
          h("label", {}, "Series label"),
          h("input", {
            value: sec.name || "",
            placeholder: "Label",
            oninput: (e) => {
              sec.name = e.target.value;
              notifyDirty();
            },
          }),
        ),
      );
    } else if (kind === "alerts") {
      sec.rules = Array.isArray(sec.rules) ? sec.rules : [];
      sec.footer = Array.isArray(sec.footer) ? sec.footer : [];
      body = h(
        "div",
        {},
        h("div", { class: "field-label" }, "Alert rules"),
        ...sec.rules.map((rule, rIdx) =>
          h(
            "div",
            { class: "data-item-card" },
            h(
              "div",
              { class: "row" },
              h("input", {
                value: rule.entity || "",
                list: lists.all,
                placeholder: "binary_sensor.leak",
                "aria-label": "Alert entity",
                oninput: (e) => { rule.entity = e.target.value.trim(); notifyDirty(); },
              }),
              h("input", {
                value: rule.state ?? "on",
                placeholder: "trigger state (on)",
                "aria-label": "Trigger state",
                oninput: (e) => { rule.state = e.target.value.trim(); notifyDirty(); },
              }),
              h(
                "select",
                {
                  "aria-label": "Severity",
                  onchange: (e) => { rule.severity = e.target.value; notifyDirty(); },
                },
                ...["warning", "serious", "critical", "note"].map((sv) =>
                  h("option", { value: sv, selected: (rule.severity || "warning") === sv }, sv),
                ),
              ),
            ),
            h(
              "div",
              { class: "row" },
              h("input", {
                value: rule.title || "",
                placeholder: "Alert title",
                "aria-label": "Alert title",
                oninput: (e) => { rule.title = e.target.value; notifyDirty(); },
              }),
              h("input", {
                value: rule.sub || "",
                placeholder: "Detail / subtitle",
                "aria-label": "Alert detail",
                oninput: (e) => { rule.sub = e.target.value; notifyDirty(); },
              }),
              h(
                "button",
                {
                  type: "button",
                  class: "quiet danger",
                  onclick: () => { sec.rules.splice(rIdx, 1); notifyDirty(); draw(); },
                },
                "Remove rule",
              ),
            ),
          ),
        ),
        h(
          "button",
          {
            type: "button",
            class: "btn-sm",
            onclick: () => {
              sec.rules.push({ entity: "", state: "on", severity: "warning", title: "" });
              notifyDirty();
              draw();
            },
          },
          "+ Add rule",
        ),
        h("label", {}, "Footer notes (one per line)"),
        h(
          "textarea",
          {
            class: "mini-textarea",
            rows: 2,
            placeholder: "Optional footer lines (supports {{ states('sensor.x') }})",
            oninput: (e) => {
              const lines = e.target.value.split("\n").filter((l) => l.trim() !== "");
              if (lines.length) sec.footer = lines;
              else delete sec.footer;
              notifyDirty();
            },
          },
          (sec.footer || []).join("\n"),
        ),
      );
    } else {
      // stats, status, gauge
      sec.entities = Array.isArray(sec.entities) ? sec.entities : [];
      body = h(
        "div",
        {},
        ...sec.entities.map((row, rIdx) => {
          // the row's name and entity on top of its card, so which row it is (and which one Remove takes) is plain
          const headName = h("strong", {}, rowLabel(row));
          const headEntity = h("code", {}, row.entity || "");
          const removeBtn = h(
            "button",
            {
              type: "button",
              class: "quiet danger",
              "aria-label": `Remove ${rowLabel(row)}`,
              title: `Remove ${rowLabel(row)}`,
              onclick: () => removeRow(sec, row),
            },
            "Remove",
          );
          const renamed = () => {
            headName.textContent = rowLabel(row);
            headEntity.textContent = row.entity || "";
            removeBtn.setAttribute("aria-label", `Remove ${rowLabel(row)}`);
            removeBtn.setAttribute("title", `Remove ${rowLabel(row)}`);
          };
          return h(
            "div",
            { class: "data-item-card" },
            h("div", { class: "data-item-head" }, headName, headEntity),
            h(
              "div",
              { class: "row" },
              h("input", {
                value: row.entity || "",
                list: kind === "status" ? lists.all : lists.sensor,
                placeholder: "sensor.temperature",
                "aria-label": "Entity",
                oninput: (e) => { row.entity = e.target.value.trim(); renamed(); notifyDirty(); },
              }),
              h("input", {
                value: row.name || "",
                placeholder: "Label",
                "aria-label": "Label",
                oninput: (e) => { row.name = e.target.value; renamed(); notifyDirty(); },
              }),
              kind === "status"
                ? h(
                    "select",
                    {
                      "aria-label": "Explicit state",
                      onchange: (e) => {
                        if (e.target.value) row.state = e.target.value;
                        else delete row.state;
                        notifyDirty();
                      },
                    },
                    h("option", { value: "", selected: !row.state }, "Auto state"),
                    ...["up", "warn", "down", "unknown"].map((st) =>
                      h("option", { value: st, selected: row.state === st }, st),
                    ),
                  )
                : h("input", {
                    value: row.unit || "",
                    placeholder: "Unit (auto)",
                    "aria-label": "Unit",
                    oninput: (e) => {
                      if (e.target.value) row.unit = e.target.value;
                      else delete row.unit;
                      notifyDirty();
                    },
                  }),
            ),
            kind === "status"
              ? h("input", {
                  value: row.detail || "",
                  placeholder: "Detail line (optional, supports {{ states('...') }})",
                  oninput: (e) => {
                    if (e.target.value) row.detail = e.target.value;
                    else delete row.detail;
                    notifyDirty();
                  },
                })
              : null,
            kind === "gauge"
              ? h(
                  "div",
                  { class: "row" },
                  h("input", {
                    type: "number",
                    step: "any",
                    value: row.min ?? 0,
                    placeholder: "Min",
                    "aria-label": "Min",
                    oninput: (e) => {
                      const n = optNum(e.target.value);
                      if (n === undefined) delete row.min;
                      else row.min = n;
                      notifyDirty();
                    },
                  }),
                  h("input", {
                    type: "number",
                    step: "any",
                    value: row.max ?? 100,
                    placeholder: "Max",
                    "aria-label": "Max",
                    oninput: (e) => {
                      const n = optNum(e.target.value);
                      if (n === undefined) delete row.max;
                      else row.max = n;
                      notifyDirty();
                    },
                  }),
                  h("input", {
                    value: row.sub || "",
                    placeholder: "Subtitle (optional)",
                    oninput: (e) => {
                      if (e.target.value) row.sub = e.target.value;
                      else delete row.sub;
                      notifyDirty();
                    },
                  }),
                )
              : null,
            kind === "stats"
              ? h(
                  "div",
                  { class: "row" },
                  h("input", {
                    value: row.sub || "",
                    placeholder: "Subtitle (optional)",
                    oninput: (e) => {
                      if (e.target.value) row.sub = e.target.value;
                      else delete row.sub;
                      notifyDirty();
                    },
                  }),
                  h(
                    "label",
                    { class: "check compact" },
                    h("input", {
                      type: "checkbox",
                      checked: !!row.trend,
                      onchange: (e) => {
                        if (e.target.checked) row.trend = true;
                        else delete row.trend;
                        notifyDirty();
                      },
                    }),
                    "Sparkline",
                  ),
                )
              : null,
            kind === "stats" || kind === "gauge" ? renderThresholdsRow(row) : null,
            h(
              "div",
              { class: "actions end compact-actions" },
              h(
                "button",
                {
                  type: "button",
                  class: "quiet icon-btn",
                  disabled: rIdx === 0,
                  onclick: () => {
                    [sec.entities[rIdx - 1], sec.entities[rIdx]] = [sec.entities[rIdx], sec.entities[rIdx - 1]];
                    notifyDirty();
                    draw();
                  },
                },
                "↑",
              ),
              h(
                "button",
                {
                  type: "button",
                  class: "quiet icon-btn",
                  disabled: rIdx === sec.entities.length - 1,
                  onclick: () => {
                    [sec.entities[rIdx + 1], sec.entities[rIdx]] = [sec.entities[rIdx], sec.entities[rIdx + 1]];
                    notifyDirty();
                    draw();
                  },
                },
                "↓",
              ),
              removeBtn,
            ),
          );
        }),
        h(
          "button",
          {
            type: "button",
            class: "btn-sm",
            onclick: () => {
              if (kind === "gauge") sec.entities.push({ entity: "", name: "", min: 0, max: 100, unit: "%" });
              else if (kind === "status") sec.entities.push({ entity: "", name: "" });
              else sec.entities.push({ entity: "", name: "", unit: "" });
              notifyDirty();
              draw();
            },
          },
          "+ Add item",
        ),
      );
    }

    const isCollapsed = collapsed.has(sec);
    const name = sec.title || `Section ${idx + 1}`;
    const toggle = () => {
      if (collapsed.has(sec)) collapsed.delete(sec);
      else collapsed.add(sec);
      keepCollapsed();
      draw(false, false);
    };
    const pageAt = (doc.pages || []).indexOf(pg);
    const head = h(
        "div",
        { class: "section-card-head", "data-sec-idx": String(idx) },
        h("button", {
          type: "button",
          class: "quiet icon-btn section-toggle",
          "aria-expanded": isCollapsed ? "false" : "true",
          "aria-label": `${isCollapsed ? "Expand" : "Collapse"} ${name}`,
          title: isCollapsed ? "Expand" : "Collapse",
          onclick: toggle,
        }, isCollapsed ? "▸" : "▾"),
        h("span", { class: "pill" }, kind),
        h("strong", { class: "section-name", onclick: toggle }, name),
        isCollapsed ? h("span", { class: "section-sum" }, sectionSummary(sec)) : null,
        h("span", { class: "pill pill-warn", "data-mark-unsaved": "1", title: "Changed since the last save",
                    hidden: !sectionChanged(saved, pg.id, idx, sec) }, "Unsaved"),
        h("span", { class: "pill pill-bad", "data-mark-error": "1", title: "The preview found a problem in this section",
                    hidden: !(previewError && previewError.page === pageAt && previewError.section === idx) }, "Error"),
        h(
          "div",
          { class: "section-card-actions" },
          h(
            "button",
            {
              type: "button",
              class: "quiet icon-btn",
              title: "Move section up",
              disabled: idx === 0,
              onclick: () => {
                [pg.sections[idx - 1], pg.sections[idx]] = [pg.sections[idx], pg.sections[idx - 1]];
                notifyDirty();
                draw();
              },
            },
            "↑",
          ),
          h(
            "button",
            {
              type: "button",
              class: "quiet icon-btn",
              title: "Move section down",
              disabled: idx === pg.sections.length - 1,
              onclick: () => {
                [pg.sections[idx + 1], pg.sections[idx]] = [pg.sections[idx], pg.sections[idx + 1]];
                notifyDirty();
                draw();
              },
            },
            "↓",
          ),
          h(
            "button",
            {
              type: "button",
              class: "quiet danger icon-btn",
              title: "Remove section",
              disabled: pg.sections.length <= 1,
              onclick: () => {
                pg.sections.splice(idx, 1);
                notifyDirty();
                draw();
              },
            },
            "×",
          ),
        ),
      );
    if (isCollapsed) return h("div", { class: "section-card collapsed" }, head);
    return h(
      "div",
      { class: "section-card" },
      head,
      h(
        "div",
        { class: "row" },
        h(
          "div",
          {},
          h("label", {}, "Section title"),
          h("input", {
            value: sec.title || "",
            placeholder: "Title",
            oninput: (e) => { sec.title = e.target.value; notifyDirty(); },
          }),
        ),
        h(
          "div",
          {},
          h("label", {}, "Summary (optional)"),
          h("input", {
            value: sec.summary || "",
            placeholder: "e.g. {{ states('sensor.load') }}",
            oninput: (e) => {
              if (e.target.value) sec.summary = e.target.value;
              else delete sec.summary;
              notifyDirty();
            },
          }),
        ),
        h(
          "div",
          {},
          h("label", {}, "Columns (0 = auto)"),
          h("input", {
            type: "number",
            min: 0,
            max: 12,
            value: sec.columns ?? 0,
            oninput: (e) => {
              const n = Math.max(0, Math.min(12, Math.round(num(e.target.value, 0))));
              if (n > 0) sec.columns = n;
              else delete sec.columns;
              notifyDirty();
            },
          }),
        ),
      ),
      body,
      undoRemoved && undoRemoved.sec === sec
        ? h(
            "div",
            { class: "undo-bar", role: "status" },
            h("span", {}, undoRemoved.text),
            h("button", { type: "button", class: "btn-sm", onclick: () => undoRemove() }, "Undo"),
          )
        : null,
    );
  }

  function renderDataEditor(pg) {
    pg.sections = Array.isArray(pg.sections) && pg.sections.length ? pg.sections : [createBlankSection("stats")];
    const layoutRow = h(
      "div",
      { class: "layout-picker" },
      ...DATA_LAYOUTS.map((l) =>
        h(
          "button",
          {
            type: "button",
            class: "layout-opt" + ((pg.layout || "full") === l.id ? " on" : ""),
            onclick: () => {
              pg.layout = l.id;
              notifyDirty();
              draw();
            },
          },
          layoutThumbnail(l.id),
          h("span", {}, l.label),
        ),
      ),
    );

    const addSectionSel = h(
      "select",
      { "aria-label": "Section type to add" },
      ...SECTION_TYPES.map((st) => h("option", { value: st.id }, `${st.label} — ${st.desc}`)),
    );

    const sectionsHost = h("div", { class: "sections-host" });
    const renderSectionsIntoHost = () => {
      const allCollapsed = pg.sections.every((sec) => collapsed.has(sec));
      const setAll = (fold) => {
        for (const sec of pg.sections) {
          if (fold) collapsed.add(sec);
          else collapsed.delete(sec);
        }
        keepCollapsed();
        draw(false, false);
      };
      sectionsHost.replaceChildren(
        h("div", { class: "sections-host-head" },
          h("h4", {}, `Sections (${pg.sections.length} / 4)`),
          pg.sections.length > 1
            ? h("button", { type: "button", class: "btn-sm quiet", onclick: () => setAll(!allCollapsed) },
              allCollapsed ? "Expand all" : "Collapse all")
            : null),
        ...pg.sections.map((sec, idx) => renderSectionCard(pg, sec, idx)),
        pg.sections.length < 4
          ? h(
              "div",
              { class: "actions" },
              addSectionSel,
              h(
                "button",
                {
                  type: "button",
                  class: "btn-sm",
                  onclick: () => {
                    pg.sections.push(createBlankSection(addSectionSel.value));
                    setDataJsonError("");
                    notifyDirty();
                    draw();
                  },
                },
                "+ Add section",
              ),
            )
          : h("p", { class: "hint" }, "Maximum of 4 sections per data dashboard page."),
      );
    };
    renderSectionsIntoHost();

    const errEl = h("p", { class: "signin-err", role: "alert", hidden: !dataJsonError }, dataJsonError);
    const jsonTextarea = h(
      "textarea",
      {
        class: "json-textarea",
        "data-sections-json": "1",
        spellcheck: "false",
        oninput: (e) => {
          try {
            const parsed = JSON.parse(e.target.value);
            if (!Array.isArray(parsed) || !parsed.length || parsed.length > 4 || parsed.some((s) => !s || typeof s !== "object" || Array.isArray(s))) {
              throw new Error("Sections must be a JSON array of 1 to 4 section objects.");
            }
            pg.sections = parsed;
            setDataJsonError("");
            errEl.textContent = "";
            errEl.hidden = true;
            renderSectionsIntoHost();
            notifyDirty();
          } catch (ex) {
            setDataJsonError(`Invalid sections JSON: ${ex.message}`);
            errEl.textContent = dataJsonError;
            errEl.hidden = false;
          }
        },
      },
      JSON.stringify(pg.sections, null, 2),
    );
    const jsonDetails = h(
      "details",
      {
        class: "adv-json",
        open: advancedJsonOpen || !!dataJsonError,
        ontoggle: (e) => {
          advancedJsonOpen = e.target.open;
          if (e.target.open && !dataJsonError) {
            jsonTextarea.value = JSON.stringify(pg.sections, null, 2);
          }
        },
      },
      h("summary", {}, "Advanced: edit sections JSON directly"),
      jsonTextarea,
      errEl,
    );

    return h(
      "div",
      { class: "sub-section" },
      h("label", {}, "Dashboard layout"),
      layoutRow,
      sectionsHost,
      jsonDetails,
    );
  }

  // The pages whose buttons open `id` (a hidden page is only reached that way).
  function openersOf(id) {
    const group = pageGroupOf(doc, id) || [];
    return (doc.pages || []).filter((p) => p.id !== id
      && ((p.items || []).some((it) => it.entity === `navigate.${id}`) || navOpens(p, id) || group.includes(p.id)));
  }

  // The page a tap on the clock (or a hidden page's back arrow) goes to: the default, else the first in the swipe order.
  function wakePage() {
    const pages = doc.pages || [];
    const def = pages.find((p) => p.id === doc.default_page && p.type !== "doorbell");
    return def || pages.find((p) => !p.hidden && p.type !== "doorbell") || null;
  }

  const titleOf = (p) => (p ? p.title || p.id : "");
  const listWords = (names) => (names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`);

  // A loop of hidden pages: the top-right arrow goes to the next one (the last back to the first) and a swipe either
  // way moves through them; the top-left button stays the way home.
  function renderPageGroup(pg) {
    const group = pageGroupOf(doc, pg.id);
    // Groups swipe: only on a screen whose firmware says which way a swipe went (caps `screen.swipe`, D118, #159).
    // One that can't keeps a group it has, with a warning and Remove (D124).
    if (!capShown(capDev, "screen.swipe")) {
      return group ? keptNote({ h, dev: capDev, name: "screen.swipe", what: "A swipe group",
        instead: "only goes round with each page's top-right arrow",
        onRemove: () => {
          doc.page_groups = (doc.page_groups || []).filter((g) => g !== group);
          notifyDirty();
          draw();
        } }) : null;
    }
    const candidates = (doc.pages || []).filter((p) => p.id !== pg.id && p.hidden && p.type !== "doorbell"
      && !(group || []).includes(p.id));
    const join = (otherId) => {
      if (!otherId) return;
      doc.page_groups = Array.isArray(doc.page_groups) ? doc.page_groups : [];
      const theirs = pageGroupOf(doc, otherId);
      if (group) {
        if (theirs) theirs.splice(theirs.indexOf(otherId), 1);
        group.push(otherId);
      } else if (theirs) {
        theirs.push(pg.id);
      } else {
        doc.page_groups.push([pg.id, otherId]);
      }
      // a grouped page's top-right arrow is the group's
      for (const id of pageGroupOf(doc, pg.id) || []) {
        const p = (doc.pages || []).find((x) => x.id === id);
        if (p) delete p.nav;
      }
      notifyDirty();
      draw();
    };
    const leave = () => {
      if (group) group.splice(group.indexOf(pg.id), 1);
      notifyDirty();
      draw();
    };
    return h(
      "div",
      { class: "page-group" },
      h("div", { class: "field-label" }, "Swipe group"),
      group
        ? h("p", { class: "hint" },
          `Swipe left or right, or tap the top-right arrow, to go round: ${group.map((id) => titleOf((doc.pages || []).find((p) => p.id === id))).join(" → ")} → back to the first. The top-left button stays Home.`)
        : h("p", { class: "hint" }, "Pages in a group swipe to each other and get a top-right arrow to the next one; the top-left button stays Home."),
      candidates.length
        ? h("select", {
            "aria-label": "Add a page to the swipe group",
            onchange: (e) => join(e.target.value),
          },
          h("option", { value: "", selected: true }, group ? "Add a page to this group" : "Swipe between this page and…"),
          ...candidates.map((p) => h("option", { value: p.id },
            `${titleOf(p)}${pageGroupOf(doc, p.id) ? (group ? " (leaves its group)" : " (and its group)") : ""}`)))
        : null,
      group ? h("button", { type: "button", class: "linkish", onclick: leave }, "Leave the group") : null,
      unconfirmedNote({ h, dev: capDev, name: "screen.swipe" }),
    );
  }

  function renderReach(pg) {
    if (pg.type === "doorbell") {
      return h("p", { class: "hint" }, "Pops up over whatever the screen shows when the doorbell rings, then goes back.");
    }
    const isDefault = doc.default_page === pg.id;
    const setHidden = (hidden) => {
      pg.hidden = hidden;
      if (hidden && doc.default_page === pg.id) {
        doc.default_page = (doc.pages || []).find((p) => p.id !== pg.id && !p.hidden && p.type !== "doorbell")?.id || doc.default_page;
      }
      notifyDirty();
      draw();
    };
    let help;
    if (pg.hidden) {
      const openers = openersOf(pg.id);
      const home = wakePage();
      const back = home && home.id !== pg.id ? ` Its top-left arrow goes back to ${titleOf(home)}.` : "";
      help = openers.length
        ? `Opened by a button on ${listWords(openers.map(titleOf))}.${back}`
        : `No button opens it yet: add one on another page ("When tapped: Open a page").${back}`;
    } else {
      help = "Part of the left-right swipe between pages.";
    }
    return h(
      "div",
      { class: "reach" },
      h("div", { class: "field-label" }, "How you get here"),
      h(
        "div",
        { class: "seg", role: "group", "aria-label": "How you get here" },
        h("button", { type: "button", class: pg.hidden ? "" : "on", "aria-pressed": pg.hidden ? "false" : "true", onclick: () => setHidden(false) }, "Swipe"),
        h("button", { type: "button", class: pg.hidden ? "on" : "", "aria-pressed": pg.hidden ? "true" : "false", onclick: () => setHidden(true) }, "From a button only"),
      ),
      h("p", { class: "hint" }, help),
      pg.hidden && pg.type !== "doorbell" ? renderPageGroup(pg) : null,
      pg.hidden
        ? null
        : h("p", { class: "hint" }, isDefault
          ? [h("span", { class: "star", "aria-hidden": "true" }, "★"), " Shown first when the screen wakes"]
          : h("button", {
              type: "button",
              class: "linkish",
              onclick: () => { doc.default_page = pg.id; notifyDirty(); draw(); },
            }, "Show this page first")),
    );
  }

  async function deletePage(pg) {
    if (!await ask({ title: `Delete "${pg.title || pg.id}"?`, text: "The page and its buttons go when you save. History keeps a copy.", ok: "Delete page", danger: true })) return;
    const at = doc.pages.indexOf(pg);
    if (at < 0) return;
    doc.pages.splice(at, 1);
    if (doc.default_page === pg.id) doc.default_page = doc.pages.find((p) => p.type !== "doorbell" && !p.hidden)?.id || "";
    selectedId = doc.pages[Math.min(at, doc.pages.length - 1)]?.id || "screensaver";
    typeChangeOpen = false;
    setDataJsonError("");
    notifyDirty();
    draw();
  }

  function renderPageEditor(pg) {
    if (selectedId === "screensaver") return renderScreensaverEditor();
    if (!pg) {
      return h(
        "div",
        { class: "editor-card empty-state" },
        h("p", {}, "This screen has no pages yet."),
        h(
          "button",
          { type: "button", class: "primary", onclick: () => { pickerOpen = true; draw(); } },
          "Add a page",
        ),
      );
    }

    const idx = (doc.pages || []).indexOf(pg);
    return h(
      "div",
      { class: "editor-card" },
      h("label", { for: "page-title" }, "Page title"),
      h("input", {
        id: "page-title",
        value: pg.title || "",
        oninput: (e) => {
          pg.title = e.target.value;
          const stripTitle = root.querySelector(`[data-strip-title="${CSS.escape ? CSS.escape(pg.id) : pg.id}"]`);
          if (stripTitle) stripTitle.textContent = pg.title || pg.id;
          notifyDirty();
        },
      }),
      h("p", { class: "hint" }, "Shown at the top of the page."),
      h(
        "div",
        { class: "type-line" },
        h("span", { class: "hint" }, h("strong", {}, TYPE_LABELS[pg.type] || pg.type), `: ${TYPE_HELP[pg.type] || ""}`),
        h(
          "button",
          {
            type: "button",
            class: "linkish",
            "aria-expanded": typeChangeOpen ? "true" : "false",
            onclick: () => { typeChangeOpen = !typeChangeOpen; pickerOpen = false; draw(); },
          },
          typeChangeOpen ? "Keep this type" : "Change type",
        ),
      ),
      typeShown(pg.type) ? null : keptNote({ h, dev: capDev, name: TYPE_CAP[pg.type],
        what: `A ${TYPE_LABELS[pg.type] || pg.type} page`, instead: "doesn't show it", onRemove: () => deletePage(pg) }),
      typeChangeOpen ? renderTypeChangePicker(pg) : null,
      renderReach(pg),
      pg.type === "grid" || pg.type === "entities" ? renderItemsEditor(pg) : null,
      pg.type === "thermo" ? renderThermoEditor(pg) : null,
      pg.type === "doorbell" ? renderDoorbellEditor(pg) : null,
      pg.type === "data" ? renderDataEditor(pg) : null,
      h(
        "details",
        { class: "advanced-box" },
        h("summary", {}, "Advanced"),
        h("dl", { class: "facts" },
          h("dt", {}, "Page ID"),
          h("dd", {}, h("code", {}, pg.id), h("span", { class: "hint" }, " · made from the title when the page was added; buttons open the page by it"))),
        pg.hidden
          ? h(
              "div",
              {},
              h("label", { for: "page-up-icon" }, "Back arrow icon"),
              ...iconField({
                id: "page-up-icon",
                cls: "field-narrow",
                value: pg.up_icon || "",
                placeholder: "Automatic (mdi:arrow-up-bold)",
                set: (v) => { if (v) pg.up_icon = v; else delete pg.up_icon; },
              }),
            )
          : null,
      ),
      h(
        "div",
        { class: "page-actions" },
        h("button", {
          type: "button",
          class: "btn-sm",
          onclick: () => {
            const copy = cloneJson(pg);
            copy.title = `${pg.title || pg.id} copy`;
            copy.id = uniquePageId(copy.title, doc.pages);
            doc.pages.splice(idx + 1, 0, copy);
            selectedId = copy.id;
            typeChangeOpen = false;
            notifyDirty();
            draw();
          },
        }, "Duplicate page"),
        h("button", {
          type: "button",
          class: "btn-sm danger",
          onclick: () => deletePage(pg),
        }, "Delete page"),
      ),
    );
  }

  // One tile per page type, the current one marked.
  function renderTypeChangePicker(pg) {
    const presets = presetsShown();
    return h(
      "div",
      { class: "type-picker-panel" },
      h(
        "div",
        { class: "type-picker-head" },
        h("strong", {}, "Change this page's type"),
        h("span", { class: "hint" }, "The page keeps its title, the buttons that open it, and anything the new type can show."),
      ),
      h(
        "div",
        { class: "type-picker-grid" },
        ...presets.map((preset) => {
          const current = preset.type === pg.type;
          return h(
            "button",
            {
              type: "button",
              class: "type-tile" + (current ? " on" : ""),
              disabled: current,
              "aria-current": current ? "true" : null,
              onclick: () => applyTypeChange(pg, preset),
            },
            pageTypeThumbnail(preset.type, "md"),
            h("strong", {}, preset.label + (current ? " (now)" : "")),
            h("span", { class: "hint" }, preset.desc),
          );
        }),
      ),
    );
  }

  async function applyTypeChange(pg, preset) {
    const res = changePageType(pg, preset.type, doc);
    if (res.dropped.length) {
      const ok = await ask({
        title: `Change "${pg.title || pg.id}" to ${preset.label}?`,
        text: `A ${preset.label} page can't keep these, so they will be removed:`,
        items: [...res.dropped, ...res.notes.map((n) => `Then: ${n}`)],
        ok: "Change type",
        danger: true,
      });
      if (!ok) return;
    }
    const idx = (doc.pages || []).indexOf(pg);
    if (idx < 0) return;
    doc.pages[idx] = res.page;
    doc.default_page = res.defaultPage;
    selectedId = res.page.id;
    typeChangeOpen = false;
    setDataJsonError("");
    notifyDirty();
    draw();
    toast(`Now a ${preset.label} page.${res.notes.length ? " " + res.notes.join(" ") : ""} Save to keep it.`);
  }

  // "Add a page": the five types, each in a sentence.
  function renderPageTypePicker() {
    if (!pickerOpen) return null;
    return h(
      "div",
      { class: "type-picker-panel add-page-list" },
      h(
        "div",
        { class: "type-picker-head" },
        h("strong", {}, "Add a page"),
        h("button", { type: "button", class: "quiet", onclick: () => { pickerOpen = false; draw(); } }, "Cancel"),
      ),
      ...presetsShown().map((preset) =>
        h(
          "button",
          {
            type: "button",
            class: "add-page-item",
            onclick: () => {
              const pg = createBlankPage(preset, doc.pages);
              doc.pages.push(pg);
              if (!doc.default_page && pg.type !== "doorbell") doc.default_page = pg.id;
              selectedId = pg.id;
              setDataJsonError("");
              pickerOpen = false;
              typeChangeOpen = false;
              notifyDirty();
              draw();
            },
          },
          pageTypeThumbnail(preset.type, "sm"),
          h("span", {}, h("strong", {}, preset.label), h("span", { class: "hint" }, preset.desc)),
        ),
      ),
    );
  }

  function dimWords() {
    const secs = num(doc.sleep_timeout, 20);
    if (secs <= 0) return "Never (the screen stays on)";
    return secs % 60 === 0 ? `After ${secs / 60} minute${secs === 60 ? "" : "s"}` : `After ${secs} seconds`;
  }

  function stripItem({ id, title, sub, kind, star = false, drag = null }) {
    const attrs = {
      class: "page-strip-item" + (selectedId === id ? " on" : ""),
      role: "button",
      tabindex: "0",
      "aria-current": selectedId === id ? "true" : null,
      onclick: () => select(id),
      onkeydown: (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select(id); }
      },
    };
    if (drag) Object.assign(attrs, drag);
    return h(
      "div",
      attrs,
      pageThumbnail({ h, api, screenId: activeScreenId(), doc, pageId: id, kind, width: 160 }),
      h(
        "div",
        { class: "page-strip-meta" },
        h("div", { class: "page-strip-title" },
          h("span", { "data-strip-title": id }, title),
          star ? h("span", { class: "star", title: "Shown first when the screen wakes" }, " ★") : null),
        h("div", { class: "hint" }, sub),
      ),
      drag ? h("span", { class: "handle", title: "Drag to reorder", "aria-hidden": "true" }, "⋮⋮") : null,
    );
  }

  function select(id) {
    if (selectedId !== id) { typeChangeOpen = false; openItem = -1; }
    selectedId = id;
    setDataJsonError("");
    draw();
  }

  // Pages grouped by how the screen reaches them; the swipe group is dragged into order.
  function renderPageStrip() {
    const pages = doc.pages || [];
    const swipe = pages.filter((p) => !p.hidden && p.type !== "doorbell");
    const linked = pages.filter((p) => p.hidden && p.type !== "doorbell");
    const popups = pages.filter((p) => p.type === "doorbell");
    const saverOn = doc.screensaver?.enabled !== false;

    const dragAttrs = (pg) => ({
      draggable: "true",
      ondragstart: (e) => {
        dragIndex = pages.indexOf(pg);
        if (e.dataTransfer) e.dataTransfer.effectAllowed = "move";
      },
      ondragover: (e) => {
        e.preventDefault();
        if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      },
      ondrop: (e) => {
        e.preventDefault();
        const to = pages.indexOf(pg);
        if (dragIndex < 0 || dragIndex === to) return;
        const [moved] = pages.splice(dragIndex, 1);
        pages.splice(to, 0, moved);
        dragIndex = -1;
        notifyDirty();
        draw();
      },
    });
    const group = (label, items, empty = null) => [
      h("h4", { class: "strip-group" }, label),
      ...(items.length ? items : empty ? [h("p", { class: "hint strip-empty" }, empty)] : []),
    ];
    const openedFrom = (pg) => {
      const openers = openersOf(pg.id).map(titleOf);
      return `${TYPE_LABELS[pg.type] || pg.type} · ${openers.length ? `from ${listWords(openers)}` : "no button opens it yet"}`;
    };

    return h(
      "div",
      { class: "page-strip", role: "navigation", "aria-label": "Pages" },
      h("div", { class: "page-strip-list" },
        ...group("When idle", [stripItem({ id: "screensaver", title: doc.screensaver?.kind === "photos" ? "Photos" : "Clock", sub: saverOn ? dimWords() : "Off", kind: "screensaver" })]),
        ...group("Swipe order", swipe.map((pg) => stripItem({
          id: pg.id,
          title: pg.title || pg.id,
          sub: TYPE_LABELS[pg.type] || pg.type,
          kind: pg.type,
          star: doc.default_page === pg.id,
          drag: swipe.length > 1 ? dragAttrs(pg) : null,
        })), "None"),
        ...(linked.length ? group("Opened from a button", linked.map((pg) => stripItem({
          id: pg.id, title: pg.title || pg.id, sub: openedFrom(pg), kind: pg.type,
        }))) : []),
        ...(popups.length ? group("Pop-ups", popups.map((pg) => stripItem({
          id: pg.id, title: pg.title || pg.id, sub: "When the doorbell rings", kind: "doorbell",
        }))) : []),
      ),
      h(
        "button",
        {
          type: "button",
          class: "strip-add",
          "aria-expanded": pickerOpen ? "true" : "false",
          onclick: () => {
            pickerOpen = !pickerOpen;
            typeChangeOpen = false;
            draw();
          },
        },
        "Add a page",
      ),
    );
  }

  // Show the selected page on the real screen now (or ring a doorbell page), when the screen can take it.
  function renderLiveButton() {
    if (!live) return null;
    const pg = currentPage();
    const ring = pg?.type === "doorbell";
    const why = live.reason(selectedId);
    return h(
      "div",
      { class: "live-now" },
      h("button", {
        type: "button",
        class: "btn-sm",
        disabled: !!why,
        title: why || "",
        onclick: async () => {
          try {
            if (ring) await live.ring(selectedId);
            else await live.show(selectedId);
          } catch (ex) {
            toast(ex.message, true);
          }
        },
      }, ring ? "Ring it on the screen" : "Show on the screen now"),
      why ? h("span", { class: "hint" }, why) : null,
    );
  }

  // A click on a button in the preview opens that button's editor: the firmware's own UI says what was tapped.
  async function previewClick(e) {
    const pg = currentPage();
    if (!pg || !(pg.type === "grid" || pg.type === "entities") || wasmBroken) return;
    const canvas = e.target;
    const rect = canvas.getBoundingClientRect?.();
    if (!rect || !rect.width) return;
    let screen;
    try { screen = await getScreen(drawAs()); } catch { return; }
    const x = Math.round(((e.clientX - rect.left) / rect.width) * screen.width);
    const y = Math.round(((e.clientY - rect.top) / rect.height) * screen.height);
    if (y < screen.height * 0.15) return;   // the title bar: its arrows open the next page, not a button
    // the WASM screen is shared with the page pictures: put this page back on it before tapping
    screen.reset().feed(lastMessages).advance(50);   // a frame first, so the page is laid out to be tapped
    screen.events();
    const tapped = screen.tap(x, y).flatMap((ev) => ev.split(",").slice(2));
    const idx = pg.items.findIndex((it) => it.entity && it.entity !== "delete" && tapped.includes(it.entity));
    if (idx >= 0) {
      openItem = idx;
      draw();
      root.querySelector(`[data-item-row="${idx}"]`)?.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
    } else {
      schedulePreview(true);   // the tap may have changed what the preview shows: draw the page again
    }
  }

  function renderPreviewPane() {
    const boardInfo = BOARDS.find((b) => b.id === drawAs()) || BOARDS[0];
    const bg = doc.background || "ha-dark";
    return h(
      "aside",
      { class: "preview-pane", "aria-label": "Preview" },
      h(
        "div",
        { class: "preview-head" },
        h("strong", {}, "Preview"),
        h("span", { class: "hint", "data-preview-board": "1" }, boardInfo.label,
          !BOARD_IDS.includes(doc.board) && reportedSize()
            ? ` · the nearest preview to this screen's ${reportedSize().w}×${reportedSize().h}` : ""),
      ),
      h(
        "div",
        { class: "preview-bezel" },
        h("canvas", {
          class: "preview-canvas",
          "data-preview-canvas": "1",
          width: boardInfo.width,
          height: boardInfo.height,
          "aria-label": "Preview of the page as the screen draws it",
          onclick: (e) => previewClick(e),
        }),
      ),
      h("p", { class: "signin-err", "data-preview-err": "1", hidden: true }),
      h(
        "div",
        { class: "preview-tools" },
        h(
          "div",
          { class: "seg", role: "group", "aria-label": "Background" },
          ...[["ha-dark", "Dark"], ["black", "Black"]].map(([v, l]) => h("button", {
            type: "button",
            class: bg === v ? "on" : "",
            "aria-pressed": bg === v ? "true" : "false",
            onclick: () => { doc.background = v; notifyDirty(); draw(); },
          }, l)),
        ),
        renderLiveButton(),
      ),
      h("p", { class: "hint" }, "Changes show here as you make them; the screen gets them when you save."),
      h(
        "details",
        { class: "preview-cmds-box" },
        h("summary", {}, "For troubleshooting"),
        h("p", { class: "hint" }, "The messages sent to the screen for this page."),
        h("pre", { class: "preview-fallback", "data-preview-cmds": "1" }, ""),
      ),
    );
  }

  function draw(force = false, preview = true) {
    if (destroyed || (!force && !root.isConnected)) return;
    if (selectedId !== "screensaver" && !(doc.pages || []).some((p) => p.id === selectedId)) {
      selectedId = doc.default_page || doc.pages?.[0]?.id || "screensaver";
    }
    // the picker is null while closed: replaceChildren(null) would print "null", so it is left out instead
    root.replaceChildren(
      buildDatalists(),
      h(
        "div",
        { class: "designer-grid" },
        renderPageStrip(),
        h("div", { class: "designer-editor" }, ...[renderPageTypePicker(), renderPageEditor(currentPage())].filter((el) => el != null)),
        renderPreviewPane(),
      ),
    );
    if (preview) schedulePreview(true);
    else markSections();
  }

  draw(true);

  return {
    triggerPreview(immediate = false) {
      schedulePreview(immediate);
    },
    refresh() {
      draw(true);
    },
    destroy() {
      destroyed = true;
      clearTimeout(previewTimer);
    },
  };
}

// Backwards-compatible export (the standalone Screens tab moved into each Device's editor).
export function mountScreens({ main }) {
  if (typeof location !== "undefined") {
    location.hash = "#devices";
  } else if (main) {
    main.replaceChildren();
  }
}
