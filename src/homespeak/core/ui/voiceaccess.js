// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Settings > Services > Home Assistant (the link's state, Test connection) and the Voice access page
// (#settings/voice-access): which Home Assistant things voice can use, by area and device, with spoken names.
// Changes stay a draft until Save; the server writes them into entities.yaml (core/voice_access.py, D68).
import { saveControls, setUnsaved } from "./unsaved.js";
import { KINDS, deviceState, group, makeDraft, missingSummary, safetyNote, splitNames } from "./voiceaccess-model.js";

const fmt = (n) => Number(n || 0).toLocaleString();

// ------------------------------------------------------------------ Settings > Services > Home Assistant
export async function haServiceDetails(row, { h, api, toast }) {
  if (!row) return;
  const status = row.querySelector(".status");
  const box = h("div", { class: "ha-details" }, h("p", { class: "hint" }, "Checking the link…"));
  row.insertBefore(box, row.querySelector("details"));
  let s;
  try { s = await api("GET", "api/settings/home-assistant"); } catch (x) { box.replaceChildren(h("p", { class: "hint" }, x.message)); return; }
  const linkText = !s.engine ? "Unknown: the voice engine isn't answering" : s.connected ? "Connected" : "Not connected";
  if (status) { status.textContent = linkText; status.className = "status" + (s.connected ? " ok" : " attn"); }
  const result = h("span", { class: "hint", role: "status" });
  const test = h("button", { type: "button", onclick: async () => {
    test.disabled = true; result.textContent = "Testing…";
    try {
      const r = await api("POST", "api/settings/home-assistant/test");
      result.textContent = `Home Assistant answered: version ${r.version || "unknown"}, ${fmt(r.entities)} entities.`;
    } catch (x) { result.textContent = `No answer: ${x.message}`; }
    test.disabled = false;
  } }, "Test connection");
  const tokenText = { environment: "Set on the server", store: "Saved here", missing: "Not set" }[s.token] || s.token;
  box.replaceChildren(
    h("dl", { class: "facts" },
      h("dt", {}, "Link"), h("dd", {}, s.connected ? `Connected${s.version ? ` · Home Assistant ${s.version}` : ""}` : linkText),
      h("dt", {}, "Address"), h("dd", {}, s.url ? h("span", { class: "mono" }, s.url) : "Not set", h("span", { class: "hint" }, " · set on the server (HA_URL)")),
      h("dt", {}, "Token"), h("dd", {}, tokenText, h("span", { class: "hint" }, " · never shown")),
      ...(s.ha_entities != null ? [h("dt", {}, "Entities"), h("dd", {}, `${fmt(s.ha_entities)} in Home Assistant · ${fmt(s.voice_entities)} for voice`)] : []),
      ...(s.entity_error ? [h("dt", {}, "Problems"), h("dd", { class: "hint" }, s.entity_error)] : [])),
    h("div", { class: "actions" }, h("a", { class: "btn primary", href: "#settings/voice-access" }, "Choose what voice can use"), test, result),
  );
}

// ------------------------------------------------------------------ the Voice access page
export async function mountVoiceAccess({ h, api, toast, main, reloadNote }) {
  const draft = makeDraft();
  const filters = { text: "", kinds: new Set(), show: "all", extras: false, draft };
  let data = null;
  let alive = true;
  const openAreas = new Set();

  const summary = h("p", { class: "hint" }, "Reading Home Assistant…");
  const banner = h("div", { class: "banner", hidden: true });
  const list = h("div", { class: "va-list" });
  const controls = saveControls({ h, onSave: doSave, onDiscard: () => { draft.clear(); render(); } });
  const search = h("input", { type: "search", placeholder: "Search by name, room or entity", "aria-label": "Search",
    oninput: () => { filters.text = search.value; render(); } });
  const show = h("select", { "aria-label": "Show", onchange: () => { filters.show = show.value; render(); } },
    h("option", { value: "all" }, "Everything"), h("option", { value: "on" }, "On for voice"),
    h("option", { value: "off" }, "Not on"), h("option", { value: "missing" }, "Missing lights and switches"));
  const kindButtons = KINDS.map((k) => h("button", { type: "button", class: "va-kind", "aria-pressed": "false", onclick: (ev) => {
    if (filters.kinds.has(k.id)) filters.kinds.delete(k.id); else filters.kinds.add(k.id);
    ev.currentTarget.setAttribute("aria-pressed", String(filters.kinds.has(k.id)));
    render();
  } }, k.label));
  const extras = h("label", { class: "check va-extras" },
    h("input", { type: "checkbox", onchange: (e) => { filters.extras = e.target.checked; render(); } }),
    "Show hidden and settings entities");
  const importBtn = h("button", { type: "button", onclick: doImport }, "Import from Home Assistant");

  main.replaceChildren(
    h("div", { class: "editor-head" },
      h("a", { class: "back-link", href: "#settings" }, "← Settings"),
      h("div", { class: "page-head" },
        h("div", {}, h("h1", { class: "page-title" }, "Voice access"),
          h("p", { class: "hint" }, "What the assistant can see and control in Home Assistant. New things in Home Assistant start off.")),
        h("div", { class: "va-head-actions" }, importBtn, controls.render()))),
    banner,
    h("section", { class: "panel va-tools" },
      summary,
      h("p", { class: "hint va-safe-mode" }, "Safe mode is on for the whole house: locks, garage doors, alarms and door openers only answer ",
        "\"is it locked?\" and lock or close, whatever is turned on here. Who is talking never changes that."),
      h("div", { class: "va-filter-row" }, search, show),
      h("div", { class: "va-kinds", role: "group", "aria-label": "Kinds" }, ...kindButtons),
      extras),
    list,
    h("div", { class: "va-foot" }, controls.render()),
  );

  async function load() {
    data = await api("GET", "api/voice-access");
    if (!alive) return;
    if (!openAreas.size) for (const e of data.entities) if (e.on || e.missing) openAreas.add(e.area_id || "");
    render();
  }

  function setDirty() {
    controls.set(draft.size > 0);
    setUnsaved("voice-access", draft.size > 0);
  }

  function render() {
    if (!data) return;
    setDirty();
    const src = data.source === "ha" ? "" : data.source === "saved" ? " (Home Assistant isn't answering: from the list saved when Homespeak started)" : " (Home Assistant isn't connected)";
    summary.textContent = `${fmt(data.voice_count)} on for voice · ${fmt(data.entities.length)} in Home Assistant${src}`;
    const miss = missingSummary({ ...data, missing: (data.missing || []).filter((id) => {
      const e = data.entities.find((x) => x.entity_id === id);
      return e && !draft.on(e);
    }) });
    banner.hidden = !miss;
    if (miss) {
      banner.replaceChildren(h("div", { class: "grow" }, h("strong", {}, "Missing for voice. "), miss,
        h("div", { class: "hint" }, "Turn on the ones you want, or leave them off.")),
        h("button", { type: "button", onclick: () => { show.value = filters.show = "missing"; render(); } }, "Show them"));
    }
    const filtering = !!(filters.text || filters.kinds.size || filters.show !== "all");
    const areas = group(data, filters);
    if (!areas.length) {
      list.replaceChildren(h("p", { class: "panel hint" }, data.entities.length ? "Nothing matches." : "No entities: is Home Assistant connected?"));
      return;
    }
    list.replaceChildren(...areas.map((a) => areaBox(a, filtering)));
  }

  function areaBox(a, filtering) {
    const room = roomFor(a);
    const box = h("details", { class: "panel va-area", open: filtering || openAreas.has(a.id) || null,
      ontoggle: (e) => { if (e.target.open) openAreas.add(a.id); else openAreas.delete(a.id); } },
    h("summary", {}, h("strong", {}, a.name),
      h("span", { class: "hint" }, ` · ${a.on} of ${a.total} on for voice${room ? ` · voice calls it "${room}"` : ""}`)));
    for (const d of a.devices) box.append(deviceBox(d));
    for (const e of a.loose) box.append(entityRow(e));
    return box;
  }

  function roomFor(a) {
    const r = (data.rooms || []).find((x) => x.include_area && x.include_area === a.id);
    if (r) return r.id;
    const e = data.entities.find((x) => (x.area_id || "") === a.id && x.on);
    return e ? e.room : "";
  }

  function deviceBox(d) {
    const st = deviceState(d.entities, draft);
    const sw = h("input", { type: "checkbox", class: "switch-input", role: "switch", checked: st === "on",
      "aria-label": `Voice can use ${d.name} (all ${d.entities.length})`,
      onchange: (e) => { for (const x of d.entities) draft.setOn(x, e.target.checked); render(); } });
    sw.indeterminate = st === "mixed";
    const on = d.entities.filter((e) => draft.on(e)).length;
    return h("details", { class: "va-device" + (st === "mixed" ? " mixed" : "") },
      h("summary", {},
        h("label", { class: "switch-label", onclick: (e) => e.stopPropagation() }, sw, h("span", { class: "switch-track" })),
        h("span", { class: "va-text" }, h("span", { class: "va-name" }, d.name),
          h("span", { class: "hint" }, `Device · ${on} of ${d.entities.length} on`))),
      ...d.entities.map((e) => entityRow(e)));
  }

  function entityRow(e) {
    const on = draft.on(e);
    const changed = draft.map.has(e.entity_id);
    const sw = h("input", { type: "checkbox", class: "switch-input", role: "switch", checked: on, "aria-label": `Voice can use ${e.name}`,
      onchange: (ev) => { draft.setOn(e, ev.target.checked); render(); } });
    const text = h("div", { class: "va-text" },
      h("span", { class: "va-name" }, e.name, changed ? h("span", { class: "va-changed" }, on ? " · will be on" : " · will be off") : ""),
      h("span", { class: "hint mono" }, e.entity_id));
    if (on) text.append(namesLine(e));
    const safe = safetyNote(e.security);
    if (safe) text.append(h("span", { class: "va-safe" }, safe));
    if (e.read_only && on) text.append(h("span", { class: "hint" }, "Read only: voice says how it is, never changes it."));
    if (e.missing && !on) text.append(h("span", { class: "va-missing" }, `Not on for voice, in a room voice uses (${e.room}).`));
    if (!e.in_ha) text.append(h("span", { class: "va-missing" }, "Not found in Home Assistant."));
    if (e.domain === "script" && !on) text.append(h("span", { class: "hint" }, "A script can do anything; only turn on one that never unlocks or opens something."));
    return h("div", { class: "va-ent" + (changed ? " changed" : "") },
      h("label", { class: "switch-label" }, sw, h("span", { class: "switch-track" })), text);
  }

  function namesLine(e) {
    const names = draft.names(e);
    const line = h("span", { class: "hint va-names" },
      names.length ? `Said as: ${names.join(", ")}` : "Said as its name", " · ");
    const edit = h("button", { type: "button", class: "linkish", onclick: () => {
      const input = h("input", { type: "text", value: names.join(", "), "aria-label": `Spoken names for ${e.name}`,
        placeholder: e.aliases?.length ? e.aliases.join(", ") : `e.g. ${e.name.toLowerCase()}` });
      const done = () => { draft.setNames(e, splitNames(input.value)); render(); };
      input.addEventListener("keydown", (k) => { if (k.key === "Enter") done(); if (k.key === "Escape") render(); });
      line.replaceChildren(input, h("button", { type: "button", onclick: done }, "Done"),
        h("span", { class: "hint" }, "Comma between names. Empty: its Home Assistant name."));
      input.focus();
    } }, names.length ? "Change" : "Add names");
    line.append(edit);
    return line;
  }

  async function doSave() {
    const changes = draft.changes();
    if (!changes.length) return;
    controls.busy(true);
    try {
      const r = await api("PUT", "api/voice-access", { changes });
      toast(r.saved?.what ? `${reloadNote(r)}` : "Saved.");
      draft.clear();
      await load();
    } catch (x) { toast(x.message, true); }
    controls.busy(false);
  }

  async function doImport() {
    importBtn.disabled = true;
    let r;
    try { r = await api("GET", "api/voice-access/import"); } catch (x) { toast(x.message, true); importBtn.disabled = false; return; }
    importBtn.disabled = false;
    const dlg = document.getElementById("dialog");
    const areaName = Object.fromEntries((data.areas || []).map((a) => [a.id, a.name]));
    const boxes = r.add.map((a) => ({ a, box: h("input", { type: "checkbox", checked: a.entity_id.split(".")[0] !== "script" }) }));
    dlg.className = "dialog-wide";
    dlg.replaceChildren(
      h("h2", {}, "Import from Home Assistant"),
      h("p", { class: "hint" }, r.add.length
        ? `Home Assistant's own voice settings ("Exposed to Assist") have ${r.add.length} that Homespeak's voice can't use yet. Tick the ones to turn on; they go in the draft and nothing changes until you press Save.`
        : "Everything Home Assistant exposes to Assist is already on for voice here."),
      r.add.length ? h("ul", { class: "va-import" }, ...boxes.map(({ a, box }) => h("li", {}, h("label", { class: "check" }, box,
        h("span", {}, h("strong", {}, a.name), h("span", { class: "hint" }, ` · ${areaName[a.area_id] || "no area"}`),
          a.names.length ? h("span", { class: "hint" }, ` · said as ${a.names.join(", ")}`) : "",
          safetyNote(a.security) ? h("span", { class: "va-safe" }, ` ${safetyNote(a.security)}`) : ""))))) : "",
      r.only_here.length ? h("p", { class: "hint" }, `${r.only_here.length} on for voice here aren't exposed in Home Assistant. They stay as they are.`) : "",
      h("div", { class: "actions end" },
        h("button", { type: "button", class: "quiet", onclick: () => dlg.close() }, "Cancel"),
        r.add.length ? h("button", { type: "button", class: "primary", onclick: () => {
          let n = 0;
          for (const { a, box } of boxes) {
            if (!box.checked) continue;
            const e = data.entities.find((x) => x.entity_id === a.entity_id);
            if (!e) continue;
            draft.setOn(e, true);
            if (a.names.length) draft.setNames(e, a.names);
            n += 1;
          }
          dlg.close();
          render();
          if (n) toast(`${n} added to the draft. Check them, then Save.`);
        } }, "Add to the draft") : ""));
    dlg.showModal();
  }

  await load();
  return () => { alive = false; setUnsaved("voice-access", false); };
}
