// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Settings > Integrations: the services Homespeak uses. Settings lists the ones set up (type, provider, status);
// "Add integration" picks a type, then a provider, then connects (the key is tested before it is saved); each has
// its own page (#settings/integrations/<id>) with its keys (write-only: "Saved · never shown"), its settings, what
// uses it, and Remove. The server side is core/integrations_api.py.
import { SEASON_CHOICES } from "./photos.js";

const ICONS = {
  model: "M12 2a7 7 0 0 0-4 12.7V18h8v-3.3A7 7 0 0 0 12 2zm-3 18h6v2H9z",
  voice: "M12 15a3 3 0 0 0 3-3V5a3 3 0 0 0-6 0v7a3 3 0 0 0 3 3zm5-3a5 5 0 0 1-10 0H5a7 7 0 0 0 6 6.9V22h2v-3.1a7 7 0 0 0 6-6.9z",
  home: "M12 3 2 12h3v8h5v-5h4v5h5v-8h3z",
  maps: "M15 5.1 9 3 3 5v16l6-2.1 6 2.1 6-2V3zM15 19l-6-2.1V5l6 2.1z",
  calendar: "M7 2v2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2h-2V2h-2v2H9V2zM5 9h14v11H5z",
  bugs: "M20 8h-2.8a6 6 0 0 0-1.8-2l1.6-1.6L15.6 3l-2.2 2.2a6 6 0 0 0-2.8 0L8.4 3 7 4.4 8.6 6a6 6 0 0 0-1.8 2H4v2h2.1a6 6 0 0 0 0 2H4v2h2.8a6 6 0 0 0 10.4 0H20v-2h-2.1a6 6 0 0 0 0-2H20zm-6 8h-4v-2h4zm0-4h-4v-2h4z",
  photos: "M21 19V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2zM8.5 13.5l2.5 3 3.5-4.5 4.5 6H5z",
};
export const LEVELS = [["anyone", "Anyone"], ["known", "Anyone recognised"], ["owner", "Only its owner"]];
const LATER = { model: "More model providers later", maps: "More map providers later", photos: "More photo sources later" };

function icon(type) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  for (const [k, v] of [["viewBox", "0 0 24 24"], ["width", "20"], ["height", "20"], ["fill", "currentColor"]]) svg.setAttribute(k, v);
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", ICONS[type] || ICONS.home);
  svg.append(path);
  return svg;
}
const glyph = (h, type) => h("span", { class: "dev-glyph", "aria-hidden": "true" }, icon(type));
// how to make a key, step by step (GitHub's fine-grained token)
const stepsList = (h, steps) => (steps?.length
  ? h("ol", { class: "hint int-howto" }, steps.map((t) => h("li", {}, t))) : null);
const cap = (t) => (t ? t.charAt(0).toUpperCase() + t.slice(1) : "");
const statusEl = (h, st) => h("span", { class: "status" + (st?.level === "ok" ? " ok" : st?.level ? " attn" : "") }, cap(st?.text || ""));

// What a save tells the person: the engines read keys when they start, so a key change restarts them.
export function restartNote(res) {
  const r = res?.restarted || [];
  if (!r.length) return "Saved.";
  const which = r.length > 1 ? "The voice and screen engines restart" : r[0] === "voice" ? "The voice engine restarts" : "The screen engine restarts";
  return `Saved. ${which} to use it; devices relink in a few seconds.`;
}

// PUT body for one calendar provider's table: the rows turned on, with what was typed.
export function calendarsBody(rows) {
  return rows.filter((r) => r.read).map((r) => {
    const c = { name: r.name };
    if (r.say && r.say.trim() && r.say.trim() !== r.name) c.say = r.say.trim();
    if (r.owner) c.owner = r.owner;
    if (r.access && r.access !== (r.owner ? "owner" : "anyone")) c.access = r.access;
    return c;
  });
}

// The rows of a calendar table: every calendar the provider offers, then any saved one it no longer lists.
export function calendarRows(offered, saved, listed = true) {
  const byName = new Map(saved.map((c) => [c.name, c]));
  const rows = offered.map((o) => {
    const s = byName.get(o.name);
    return { name: o.name, label: o.label || o.name, read: !!s, say: s?.say && s.say !== o.name ? s.say : "",
             owner: s?.owner || "", access: s?.access || "anyone", gone: false };
  });
  for (const s of saved) if (!offered.some((o) => o.name === s.name)) {
    rows.push({ name: s.name, label: s.name, read: true, say: s.say !== s.name ? s.say : "", owner: s.owner || "",
                access: s.access || "anyone", gone: listed });
  }
  return rows;
}

// ------------------------------------------------------------------ Settings: the list
export async function renderIntegrations(box, { h, api }, quick = true) {
  // drawn at once with the statuses already known, then again when every check has answered
  const data = await api("GET", `api/settings/integrations${quick ? "?quick=1" : ""}`);
  if (!box.isConnected && !quick) return;
  const rows = data.integrations;
  const label = Object.fromEntries(data.types.map((t) => [t.id, t.label]));
  box.replaceChildren(
    h("div", { class: "panel-head" },
      h("div", {}, h("h2", {}, "Integrations"), h("p", { class: "hint" }, "The services Homespeak uses. Only the ones set up are listed.")),
      h("a", { class: "btn primary", href: "#settings/integrations/add" }, "Add integration")),
    rows.length ? h("div", { class: "dev-list int-list" }, rows.map((i) =>
      h("a", { class: "dev-row", href: `#settings/integrations/${i.id}` }, glyph(h, i.type),
        h("span", { class: "dev-text" },
          h("span", { class: "int-type" }, label[i.type] || i.type),
          h("span", { class: "dev-name" }, i.name, i.default ? h("span", { class: "pill pill-accent int-default" }, "Default voice") : null),
          h("span", { class: "dev-sub" }, i.detail)),
        i.status ? statusEl(h, i.status) : h("span", { class: "status" }, "Checking…"), h("span", { class: "chev", "aria-hidden": "true" }))))
      : h("p", { class: "hint" }, "Nothing yet. Add a Model and a Voice first: an agent needs both to answer."),
  );
  if (quick && rows.some((i) => !i.status)) await renderIntegrations(box, { h, api }, false).catch(() => {});
}

// ------------------------------------------------------------------ Add: a type, a provider, then connect
export async function mountAddIntegration({ h, api, toast, main, navigate, type, provider }) {
  const data = await api("GET", "api/settings/integrations");
  const types = Object.fromEntries(data.types.map((t) => [t.id, t]));
  const head = (back, title, sub) => h("div", { class: "editor-head" }, h("a", { class: "back-link", href: back[0] }, "← " + back[1]),
    h("h1", { class: "page-title" }, title), sub ? h("p", { class: "hint" }, sub) : null);
  const steps = (n) => h("ol", { class: "int-steps", "aria-label": "Steps" },
    ["Type", "Provider", "Connect"].map((s, i) => h("li", { class: i + 1 === n ? "on" : "", "aria-current": i + 1 === n ? "step" : null }, s)));

  if (!type || !types[type]) {
    main.replaceChildren(head(["#settings", "Settings"], "Add an integration"), steps(1),
      h("div", { class: "int-picks" }, data.types.map((t) => {
        const have = data.integrations.filter((i) => i.type === t.id).length;
        return h("a", { class: "int-pick", href: `#settings/integrations/add/${t.id}` }, glyph(h, t.id),
          h("span", {}, h("strong", {}, t.label), h("span", { class: "hint" }, t.what),
            have ? h("span", { class: "pill pill-muted" }, `${have} added`) : null));
      })),
      h("p", { class: "hint" }, "Voice and Calendar can have more than one provider; the others one each."));
    return;
  }
  const t = types[type];
  const provs = data.providers.filter((p) => p.type === type);
  const p = provs.find((x) => x.id === provider);
  if (!p) {
    main.replaceChildren(head(["#settings/integrations/add", "Add an integration"], `Add ${t.label}`, t.what), steps(2),
      h("div", { class: "int-picks" }, provs.map((q) => {
        const pill = q.can_add ? null : h("span", { class: "pill " + (q.why_not === "Added" ? "pill-ok" : "pill-warn") }, q.why_not);
        return q.can_add
          ? h("a", { class: "int-pick", href: `#settings/integrations/add/${type}/${q.id}` }, glyph(h, type),
              h("span", {}, h("strong", {}, q.name), h("span", { class: "hint" }, q.what)))
          : h("div", { class: "int-pick off", "aria-disabled": "true" }, glyph(h, type),
              h("span", {}, h("strong", {}, q.name), h("span", { class: "hint" }, q.what), pill));
      }),
      LATER[type] ? h("div", { class: "int-pick later", "aria-disabled": "true" }, h("span"),
        h("span", {}, h("strong", {}, "Others"), h("span", { class: "hint" }, LATER[type]))) : null));
    return;
  }
  if (!p.can_add) { navigate(`#settings/integrations/add/${type}`); return; }
  const inputs = p.secrets.map((s) => h("input", { type: s.login ? "text" : "password", id: `int-${s.key}`,
    autocomplete: s.login ? "off" : "new-password", spellcheck: "false", placeholder: s.login ? "" : "Paste it here" }));
  const url = p.id === "home_assistant" || p.id === "immich"
    ? h("input", { type: "url", id: "int-url", spellcheck: "false",
                   placeholder: p.id === "immich" ? "https://photos.example.lan" : "https://homeassistant.local:8123" })
    : null;
  const status = h("p", { class: "hint", role: "status" });
  const go = h("button", { type: "button", class: "primary", onclick: async () => {
    const secrets = Object.fromEntries(p.secrets.map((s, i) => [s.key, inputs[i].value.trim()]).filter(([, v]) => v));
    go.disabled = true; status.textContent = p.secrets.length ? "Testing…" : "Adding…";
    try {
      const res = await api("PUT", `api/settings/integrations/${p.id}`, { secrets, ...(url ? { url: url.value.trim() } : {}) });
      toast(`${p.name} added. ${restartNote(res).replace(/^Saved\. ?/, "")}`.trim());
      navigate(`#settings/integrations/${p.id}`);
    } catch (x) { status.textContent = x.message; go.disabled = false; }
  } }, p.secrets.length ? "Connect" : "Add");
  main.replaceChildren(head([`#settings/integrations/add/${type}`, `Add ${t.label}`], `Connect ${p.name}`, p.what), steps(3),
    h("section", { class: "panel editor-section int-connect" },
      url ? [h("label", { for: "int-url" }, p.id === "immich" ? "Immich server" : "Home Assistant address"), url] : null,
      p.secrets.flatMap((s, i) => [h("label", { for: `int-${s.key}` }, s.label), inputs[i]]),
      h("p", { class: "hint" }, p.help),
      stepsList(h, p.steps),
      p.secrets.length ? h("p", { class: "hint" }, "It is tested first and only saved when it answers. Saved on the server and never shown again.") : null,
      h("div", { class: "actions" }, go, h("a", { class: "btn", href: "#settings" }, "Cancel")), status));
  (url || inputs[0])?.focus();
}

// ------------------------------------------------------------------ one integration's page
export async function mountIntegration({ h, api, toast, ask, main, navigate, id }) {
  const here = location.hash;
  const d = await api("GET", `api/settings/integrations/${encodeURIComponent(id)}`);
  if (location.hash !== here) return;          // moved on while it loaded: don't draw over the next page
  const reload = () => mountIntegration({ h, api, toast, ask, main, navigate, id }).catch((x) => toast(x.message, true));
  const section = (title, ...kids) => h("section", { class: "panel editor-section" }, h("h2", {}, title), ...kids);

  const testOut = h("span", { class: "hint", role: "status" });
  const test = h("button", { type: "button", onclick: async () => {
    test.disabled = true; testOut.textContent = "Testing…";
    try { testOut.textContent = (await api("POST", `api/settings/integrations/${d.id}/test`, {})).text; }
    catch (x) { testOut.textContent = x.message; }
    test.disabled = false;
  } }, "Test connection");

  // A key: "Saved · never shown" with Replace, "Set on the server" (the environment wins), or a field to fill.
  function secretField(s) {
    const box = h("div", { class: "int-secret" });
    const draw = (editing) => {
      if (s.from === "environment") {
        box.replaceChildren(h("label", {}, s.label), h("div", { class: "secret-row" }, h("span", { class: "secret-state" }, "Set on the server · never shown")),
          h("p", { class: "hint" }, "Set in the server's environment (", h("span", { class: "mono" }, s.key), "), which wins over the page."));
        return;
      }
      const inp = h("input", { type: s.login ? "text" : "password", autocomplete: s.login ? "off" : "new-password", spellcheck: "false",
        "aria-label": s.label, placeholder: s.from === "missing" ? "Paste it here" : "Paste the new value" });
      const save = h("button", { type: "button", class: "primary", onclick: async () => {
        if (!inp.value.trim()) { toast("Paste a value first.", true); return; }
        save.disabled = true;
        try {
          const res = await api("PUT", `api/settings/integrations/${d.id}`, { secrets: { [s.key]: inp.value.trim() } });
          toast(`${res.text ? res.text + " " : ""}${restartNote(res)}`);
          reload();
        } catch (x) { toast(x.message, true); save.disabled = false; }
      } }, "Save");
      box.replaceChildren(h("label", {}, s.label), editing || s.from === "missing"
        ? h("div", { class: "secret-row" }, inp, save, s.from !== "missing" ? h("button", { type: "button", onclick: () => draw(false) }, "Cancel") : null)
        : h("div", { class: "secret-row" }, h("span", { class: "secret-state" }, "Saved · never shown"),
            h("button", { type: "button", onclick: () => { draw(true); box.querySelector("input")?.focus(); } }, "Replace")));
    };
    draw(false);
    return box;
  }

  const used = (items) => items.length ? section("Used by", h("ul", { class: "used-by" }, items)) : null;
  const agentLi = (a, text) => h("li", {}, h("a", { href: "#settings/agents" }, a.name), h("span", { class: "hint" }, text));
  const body = [];
  if (d.id === "home_assistant") body.push(...haSections(d));
  else if (d.id === "fastmail" || d.id === "ha_calendars") body.push(...(await calendarSections(d)));
  else if (d.id === "immich") body.push(...(await immichSections(d)));
  else {
    body.push(section("Connection", ...d.secrets.map(secretField), d.id === "tomtom"
      ? h("p", { class: "hint" }, "TomTom has no free test call, so the key is checked the first time it's used.")
      : h("div", { class: "actions" }, test, testOut)));
    if (d.id === "github") {
      body.push(section("Repository", h("p", {}, "Issues go to ", h("a", { href: `https://github.com/${d.repo}/issues`, target: "_blank", rel: "noopener" }, d.repo),
        d.enabled ? "." : ", but bug reports are off in voice.yaml (bug_reports: false)."),
        h("p", { class: "hint" }, "Say \"report a bug\" to any device after something goes wrong; it answers \"Filed bug N.\"")));
      body.push(section("Making the token", h("p", { class: "hint" }, d.help), stepsList(h, d.steps)));
    }
    if (d.id === "openrouter") {
      body.push(section("Models", h("p", { class: "hint" }, "Each agent picks its model on the ", h("a", { href: "#settings/agents" }, "Agents"), " page."),
        h("ul", { class: "used-by" }, d.agents.map((a) => agentLi(a, a.model)))));
    }
    if (d.id === "elevenlabs" || d.id === "fish") {
      body.push(section("Default", d.default
        ? h("p", {}, h("span", { class: "pill pill-accent" }, "Default voice"), " Listening (speech to text) on every device, and the voice of an agent left on the server default.")
        : h("p", { class: "hint" }, "ElevenLabs stays the default: it does the listening, which Fish Audio can't. An agent speaks with Fish when it picks it on the Agents page.")));
      body.push(used(d.agents.map((a) => agentLi(a, a.voice ? `speaks with ${a.voice}` : "server default voice"))));
    }
  }

  function haSections(d) {
    const env = d.url_from === "environment";
    const url = h("input", { type: "url", id: "ha-url", value: d.url || "", spellcheck: "false", disabled: env,
                             placeholder: "https://homeassistant.local:8123" });
    // the saved token only ever goes to the saved address: a new address needs the token typed with it
    const newTok = h("input", { type: "password", autocomplete: "new-password", "aria-label": "Access token for the new address",
                                placeholder: "Access token for the new address" });
    const tokWrap = h("div", { class: "secret-row", hidden: true }, newTok);
    const saveUrl = h("button", { type: "button", hidden: env, disabled: true, onclick: async () => {
      if (!newTok.value.trim()) { toast("Paste the access token for the new address too.", true); newTok.focus(); return; }
      saveUrl.disabled = true;
      try {
        const res = await api("PUT", "api/settings/integrations/home_assistant", { url: url.value.trim(), secrets: { HA_TOKEN: newTok.value.trim() } });
        toast(`${res.text} ${restartNote(res)}`); reload();
      } catch (x) { toast(x.message, true); saveUrl.disabled = false; }
    } }, "Save address");
    url.oninput = () => { const moved = url.value.trim().replace(/\/+$/, "") !== (d.url || ""); tokWrap.hidden = !moved; saveUrl.disabled = !moved; };
    const fmt = (n) => Number(n || 0).toLocaleString();
    const out = [section("Connection",
      h("dl", { class: "facts" },
        h("dt", {}, "Link"), h("dd", {}, d.connected ? `Connected${d.version ? ` · Home Assistant ${d.version}` : ""}` : "Not connected"),
        ...(d.ha_entities != null ? [h("dt", {}, "Entities"), h("dd", {}, `${fmt(d.ha_entities)} in Home Assistant · ${fmt(d.voice_entities)} for voice`)] : []),
        ...(d.entity_error ? [h("dt", {}, "Problems"), h("dd", { class: "hint" }, d.entity_error)] : [])),
      h("label", { for: "ha-url" }, "Address"), h("div", { class: "secret-row" }, url, saveUrl), tokWrap,
      env ? h("p", { class: "hint" }, "Set in the server's environment (", h("span", { class: "mono" }, "HA_URL"), "), which wins over the page.") : null,
      ...d.secrets.map(secretField),
      h("div", { class: "actions" }, test, testOut)),
    section("What voice can use",
      h("p", { class: "hint" }, "Which lights, switches, locks and so on the assistant can see and control, by room, with spoken names. New things in Home Assistant start off."),
      h("div", { class: "actions" }, h("a", { class: "btn primary", href: "#settings/voice-access" }, "Choose what voice can use")))];
    // weather and the shopping list: Home Assistant entities
    const weather = h("select", { id: "ha-weather" }, h("option", { value: "" }, "None (web search)"));
    const todo = h("select", { id: "ha-todo" }, h("option", { value: "" }, "None"));
    const saveFeat = h("button", { type: "button", class: "primary", disabled: true, onclick: async () => {
      saveFeat.disabled = true;
      const b = {};
      if (weather.value !== d.features.weather) b.weather = weather.value;
      if (todo.value !== d.features.shopping_list) b.shopping_list = todo.value;
      try { toast(restartNote(await api("PUT", "api/settings/integrations/home_assistant/features", b))); reload(); }
      catch (x) { toast(x.message, true); saveFeat.disabled = false; }
    } }, "Save");
    for (const s of [weather, todo]) s.onchange = () => { saveFeat.disabled = false; };
    api("GET", "api/ha/entities?domain=weather,todo").then((r) => {
      const ents = r.entities || [];
      const fill = (sel, dom, cur) => {
        const opts = ents.filter((e) => e.entity_id.startsWith(dom));
        if (cur && !opts.some((e) => e.entity_id === cur)) opts.unshift({ entity_id: cur, name: cur });
        sel.append(...opts.map((e) => h("option", { value: e.entity_id, selected: e.entity_id === cur }, `${e.name || e.entity_id} (${e.entity_id})`)));
        sel.value = cur || "";
      };
      fill(weather, "weather.", d.features.weather);
      fill(todo, "todo.", d.features.shopping_list);
    }).catch(() => {
      for (const [sel, cur] of [[weather, d.features.weather], [todo, d.features.shopping_list]]) if (cur) { sel.append(h("option", { value: cur }, cur)); sel.value = cur; }
    });
    out.push(section("Used for",
      h("label", { for: "ha-weather" }, "Weather"), h("div", { class: "field-narrow" }, weather),
      d.features.weather_fallback ? h("p", { class: "hint" }, `When it's unavailable: ${d.features.weather_fallback}.`) : null,
      h("label", { for: "ha-todo" }, "Shopping list"), h("div", { class: "field-narrow" }, todo),
      h("div", { class: "actions" }, saveFeat),
      h("p", { class: "hint" }, d.ha_calendars
        ? h("span", {}, "Its calendars: ", h("a", { href: "#settings/integrations/ha_calendars" }, "Home Assistant calendars"), ".")
        : h("span", {}, "Its calendars can be read too: ", h("a", { href: "#settings/integrations/add/calendar/ha_calendars" }, "add Home Assistant calendars"), "."))));
    // the screens' own token
    const scrEnv = d.screens_token === "environment";
    const scrIn = h("input", { type: "password", autocomplete: "new-password", "aria-label": "Token for screens",
      placeholder: d.screens_token === "missing" ? "Paste it here" : "Saved · paste a new one to replace it" });
    const scrSave = h("button", { type: "button", onclick: async () => {
      scrSave.disabled = true;
      try { toast(restartNote(await api("PUT", "api/settings/integrations/home_assistant/screens-token", { value: scrIn.value }))); reload(); }
      catch (x) { toast(x.message, true); scrSave.disabled = false; }
    } }, "Save");
    out.push(h("details", { class: "panel advanced-panel" },
      h("summary", {}, h("strong", {}, "Advanced"), h("span", { class: "hint" }, " · the screens' own token")),
      h("label", {}, "Token for screens"),
      scrEnv ? h("div", { class: "secret-row" }, h("span", { class: "secret-state" }, "Set on the server · never shown"))
        : h("div", { class: "secret-row" }, scrIn, scrSave),
      h("p", { class: "hint" }, "Screens talk to Home Assistant with their own token (", h("span", { class: "mono" }, "HA_SCREENS_TOKEN"),
        "). For now it can be the same as voice's. Never shown again.")));
    return out;
  }

  async function calendarSections(d) {
    const out = [];
    if (d.id === "fastmail") {
      out.push(section("Connection", d.caldav_url ? h("dl", { class: "facts" }, h("dt", {}, "Server"), h("dd", {}, h("span", { class: "mono" }, d.caldav_url))) : null,
        ...d.secrets.map(secretField), h("div", { class: "actions" }, test, testOut)));
    } else {
      out.push(section("Connection", h("p", {}, "Uses the ", h("a", { href: "#settings/integrations/home_assistant" }, "Home Assistant"), " connection. Nothing else to set up.")));
    }
    const box = h("div", {}, h("p", { class: "hint" }, "Reading the calendars…"));
    const cache = h("select", { id: "cal-cache" }, [1, 5, 15, 30, 60].map((m) => h("option", { value: String(m), selected: Number(d.cache_minutes) === m }, `${m} minute${m > 1 ? "s" : ""}`)));
    if (![1, 5, 15, 30, 60].includes(Number(d.cache_minutes))) cache.prepend(h("option", { value: String(d.cache_minutes), selected: true }, `${d.cache_minutes} minutes`));
    const save = h("button", { type: "button", class: "primary", disabled: true }, "Save");
    out.push(section("Calendars voice reads",
      h("p", { class: "hint" }, "Turn on the ones voice may read, say what each is called out loud, and who may hear it."),
      box, h("label", { for: "cal-cache" }, "Reuse fetched events for"), h("div", { class: "field-narrow" }, cache),
      h("div", { class: "actions" }, save)));
    cache.onchange = () => { save.disabled = false; };
    let rows = calendarRows([], d.calendars, false);
    try { rows = calendarRows((await api("GET", `api/settings/integrations/${d.id}/calendars`)).calendars, d.calendars); }
    catch (x) { box.before(h("p", { class: "hint bad" }, `Couldn't list the calendars: ${x.message}. Showing the ones saved.`)); }
    const people = d.people || [];
    const changed = () => { save.disabled = false; };
    box.replaceChildren(rows.length ? h("div", { class: "table-scroll" }, h("table", { class: "cal-table" },
      h("thead", {}, h("tr", {}, h("th", {}, "Read"), h("th", {}, "Calendar"), h("th", {}, "Spoken name"), h("th", {}, "Owner"), h("th", {}, "Who may hear it"))),
      h("tbody", {}, rows.map((r) => {
        const read = h("input", { type: "checkbox", checked: r.read, "aria-label": `Read ${r.label}`, onchange: (e) => { r.read = e.target.checked; changed(); } });
        const say = h("input", { value: r.say, placeholder: r.label.toLowerCase(), "aria-label": `${r.label}: spoken name`, oninput: (e) => { r.say = e.target.value; changed(); } });
        const owner = h("select", { "aria-label": `${r.label}: owner`, onchange: (e) => { r.owner = e.target.value; if (!r.owner && r.access === "owner") { r.access = "anyone"; level.value = "anyone"; } changed(); } },
          h("option", { value: "" }, "Nobody"), people.map((p) => h("option", { value: p.key, selected: p.key === r.owner }, p.name)));
        const level = h("select", { "aria-label": `${r.label}: who may hear it`, onchange: (e) => { r.access = e.target.value; changed(); } },
          LEVELS.map(([v, l]) => h("option", { value: v, selected: v === r.access }, l)));
        return h("tr", {}, h("td", {}, read), h("td", {}, r.label, r.gone ? h("span", { class: "hint" }, " (not on the account now)") : null,
          r.label !== r.name ? h("div", { class: "hint mono" }, r.name) : null), h("td", {}, say), h("td", {}, owner), h("td", {}, level));
      })))) : h("p", { class: "hint" }, "No calendars to read."));
    save.onclick = async () => {
      if (rows.some((r) => r.read && r.access === "owner" && !r.owner)) { toast("A calendar only its owner may hear needs an owner.", true); return; }
      save.disabled = true;
      try { toast(restartNote(await api("PUT", `api/settings/integrations/${d.id}/calendars`, { calendars: calendarsBody(rows), cache_minutes: Number(cache.value) }))); reload(); }
      catch (x) { toast(x.message, true); save.disabled = false; }
    };
    out.push(section("Used by", h("ul", { class: "used-by" }, h("li", {}, "Every agent", h("span", { class: "hint" }, "\"What's on tomorrow?\"")),
      h("li", {}, "The briefing", h("span", { class: "hint" }, "the first thing on the calendar")))));
    return out;
  }

  async function immichSections(d) {
    const cfg = await api("GET", "api/photos");
    const url = h("input", { type: "url", id: "im-url", value: cfg.url || "", spellcheck: "false", placeholder: "https://photos.example.lan" });
    const keyIn = h("input", { type: "password", id: "im-key", autocomplete: "new-password",
      placeholder: cfg.key === "store" || cfg.key === "environment" ? "Saved · paste a new key to replace it" : "Paste the API key" });
    const saveConn = h("button", { type: "button", onclick: async () => {
      saveConn.disabled = true;
      try {
        const res = await api("PUT", "api/settings/integrations/immich", { url: url.value.trim(), secrets: keyIn.value.trim() ? { IMMICH_API_KEY: keyIn.value.trim() } : {} });
        toast(`${res.text || "Saved."} Screens set to Photos use it now.`); reload();
      } catch (x) { toast(x.message, true); saveConn.disabled = false; }
    } }, "Save");
    const out = [section("Connection",
      h("label", { for: "im-url" }, "Immich server"), url,
      h("p", { class: "hint" }, "Changing the server clears the saved key and the albums: the key is only ever sent to the server it was made for."),
      cfg.key === "environment" ? secretField(d.secrets[0]) : [h("label", { for: "im-key" }, "API key"), keyIn],
      h("p", { class: "hint" }, d.help),
      h("div", { class: "actions" }, saveConn, test, testOut))];
    const chosen = new Set(cfg.albums || []);
    const list = h("div", { class: "photo-albums" }, h("p", { class: "hint" }, "Reading the albums…"));
    const season = h("select", { id: "im-season" }, ...(SEASON_CHOICES.some(([n]) => n === (cfg.season_days ?? 21)) ? SEASON_CHOICES
      : [...SEASON_CHOICES, [cfg.season_days, `Within ${cfg.season_days} days of today's date`]]).map(([n, l]) => h("option", { value: String(n), selected: n === (cfg.season_days ?? 21) }, l)));
    const save = h("button", { type: "button", class: "primary", disabled: true }, "Save");
    season.onchange = () => { save.disabled = false; };
    let albums = null;
    api("POST", "api/photos/albums", {}).then((r) => {
      albums = r.albums;
      const gone = [...chosen].filter((a) => !albums.some((x) => x.id === a));
      list.replaceChildren(
        gone.length ? h("div", { class: "banner" }, h("div", { class: "grow" }, h("strong", {}, `${gone.length} album${gone.length > 1 ? "s" : ""} missing. `),
          "Deleted on the server, or no longer shared with the key's user. Save drops it.")) : null,
        ...(albums.length ? albums.map((a) => h("label", { class: "check" },
          h("input", { type: "checkbox", checked: chosen.has(a.id), onchange: (e) => { if (e.target.checked) chosen.add(a.id); else chosen.delete(a.id); save.disabled = false; } }),
          `${a.name || "(no name)"} `, h("span", { class: "hint" }, `${a.count} photo${a.count === 1 ? "" : "s"}`)))
          : [h("p", { class: "hint" }, "This server has no albums the key can read.")]));
      if (gone.length) save.disabled = false;
    }).catch((x) => list.replaceChildren(h("p", { class: "hint" }, `Couldn't read the albums: ${x.message}`)));
    save.onclick = async () => {
      save.disabled = true;
      const ids = [...chosen].filter((a) => !albums || albums.some((x) => x.id === a));
      try {
        await api("PUT", "api/photos", { albums: ids, season_days: Number(season.value) });
        toast(ids.length ? "Saved. Screens set to Photos show these albums." : "Saved. No album is chosen, so screens set to Photos stay on their pages.");
        reload();
      } catch (x) { toast(x.message, true); save.disabled = false; }
    };
    out.push(section("Albums the screens show", list,
      h("label", { for: "im-season" }, "Same time of year"), h("div", { class: "field-narrow" }, season),
      h("p", { class: "hint" }, "Photos taken around today's date in earlier years come first (3 in 4 when the albums have enough); the rest of the albums fill in. Two portrait photos share the screen."),
      h("div", { class: "actions" }, save)));
    out.push(used(d.screens.map((s) => h("li", {}, h("a", { href: `#devices/${encodeURIComponent(s)}` }, s), h("span", { class: "hint" }, "screensaver: Photos")))));
    return out;
  }

  const remove = h("button", { type: "button", class: "danger", onclick: async () => {
    const ok = await ask({ title: `Remove ${d.name}?`, text: "What stops working:", items: d.breaks, ok: "Remove", danger: true });
    if (!ok) return;
    try {
      const res = await api("DELETE", `api/settings/integrations/${d.id}`);
      toast(`${d.name} removed.${res.restarted?.length ? " " + restartNote(res).replace(/^Saved\. /, "") : ""}`);
      navigate("#settings");
    } catch (x) { toast(x.message, true); }
  } }, `Remove ${d.name}`);
  const fromEnv = d.from_server.length;
  if (location.hash !== here) return;
  main.replaceChildren(
    h("div", { class: "editor-head" }, h("a", { class: "back-link", href: "#settings" }, "← Settings"),
      h("div", { class: "editor-head-row" },
        h("div", {}, h("h1", { class: "page-title" }, d.name, d.default ? h("span", { class: "pill pill-accent int-default" }, "Default voice") : null),
          h("p", { class: "hint" }, `${d.type_label} · ${d.what}`)),
        statusEl(h, d.status))),
    ...body.filter(Boolean),
    h("section", { class: "panel editor-section" }, h("h2", {}, "Remove"),
      h("div", { class: "danger-zone" },
        h("p", { class: "hint", style: "margin:0" }, fromEnv
          ? `Set on the server (${d.from_server.join(", ")} in its environment), so it can't be removed here: take it out of the server's environment.`
          : `Deletes the saved ${d.secrets.length ? "keys and " : ""}settings for ${d.name}. You're asked first, with what stops working.`),
        fromEnv ? null : remove)),
  );
}
