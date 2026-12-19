// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The entity picker: every <input list="…"> on the page (Home Assistant entities, pages, brightness sources)
// gets this list instead of the browser's own. The browser's datalist only shows what matches the text already in
// the box, so opening a filled-in picker showed one entity. Here, opening it (click, focus, arrow down) shows the
// whole list with the current one marked and scrolled to; it narrows only once the person types. The options are
// still the page's <datalist>, so a picker limited to some domains (climate, cameras…) stays limited.

const MAX_SHOWN = 1500;

/** The options to show: all of them until the person has typed, then those matching every word typed. */
export function comboItems(options, text, typed) {
  if (!typed) return options;
  const words = String(text || "").toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return options;
  return options.filter((o) => {
    const hay = `${o.value} ${o.label}`.toLowerCase();
    return words.every((w) => hay.includes(w));
  });
}

function readOptions(listId) {
  const dl = document.getElementById(listId);
  if (!dl) return [];
  return [...dl.querySelectorAll("option")].map((o) => ({ value: o.value, label: (o.label || o.textContent || "").trim() }));
}

let seq = 0;

function enhance(input) {
  if (input.dataset.combo) return;
  const listId = input.getAttribute("list");
  input.dataset.combo = listId;
  input.removeAttribute("list");          // no native dropdown competing with this one
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");
  input.setAttribute("autocomplete", "off");
}

const state = { input: null, pop: null, items: [], active: -1, typed: false, dispatching: false };

function close() {
  if (state.pop) state.pop.remove();
  if (state.input) {
    state.input.setAttribute("aria-expanded", "false");
    state.input.removeAttribute("aria-activedescendant");
  }
  state.input = null;
  state.pop = null;
  state.items = [];
  state.active = -1;
}

function place() {
  const { input, pop } = state;
  if (!input || !pop) return;
  const r = input.getBoundingClientRect();
  const below = window.innerHeight - r.bottom;
  const up = below < 220 && r.top > below;
  pop.style.left = `${Math.max(4, r.left)}px`;
  pop.style.width = `${Math.max(r.width, 240)}px`;
  pop.style.maxHeight = `${Math.max(140, Math.min(320, (up ? r.top : below) - 12))}px`;
  if (up) { pop.style.top = ""; pop.style.bottom = `${window.innerHeight - r.top + 4}px`; }
  else { pop.style.bottom = ""; pop.style.top = `${r.bottom + 4}px`; }
}

function setActive(i, scroll = true) {
  const { pop } = state;
  if (!pop) return;
  const rows = pop.querySelectorAll("[role=option]");
  rows.forEach((el, n) => el.classList.toggle("active", n === i));
  state.active = i;
  if (i >= 0 && rows[i]) {
    state.input.setAttribute("aria-activedescendant", rows[i].id);
    if (scroll) rows[i].scrollIntoView({ block: "nearest" });
  } else {
    state.input.removeAttribute("aria-activedescendant");
  }
}

function render() {
  const { input } = state;
  const all = readOptions(input.dataset.combo);
  state.items = comboItems(all, input.value, state.typed);
  const pop = state.pop;
  pop.replaceChildren();
  const current = input.value.trim();
  const shown = state.items.slice(0, MAX_SHOWN);
  shown.forEach((o, n) => {
    const row = document.createElement("div");
    row.id = `${pop.id}-${n}`;
    row.setAttribute("role", "option");
    row.className = "combo-opt" + (o.value === current ? " current" : "");
    row.setAttribute("aria-selected", o.value === current ? "true" : "false");
    const name = document.createElement("span");
    name.className = "combo-name";
    name.textContent = o.label || o.value;
    row.append(name);
    if (o.label && o.label !== o.value) {
      const id = document.createElement("span");
      id.className = "combo-id";
      id.textContent = o.value;
      row.append(id);
    }
    row.addEventListener("mousedown", (e) => { e.preventDefault(); choose(o.value); });
    pop.append(row);
  });
  if (!shown.length) {
    const none = document.createElement("div");
    none.className = "combo-empty";
    none.textContent = all.length ? "Nothing matches. Keep it as typed, or change the text." : "Nothing to pick from (Home Assistant isn't connected). Type it in.";
    pop.append(none);
  } else if (state.items.length > shown.length) {
    const more = document.createElement("div");
    more.className = "combo-empty";
    more.textContent = `${state.items.length - shown.length} more: type to narrow the list.`;
    pop.append(more);
  }
  const at = shown.findIndex((o) => o.value === current);
  setActive(state.typed ? (shown.length ? 0 : -1) : at, true);
  if (!state.typed && at >= 0) pop.querySelectorAll("[role=option]")[at].scrollIntoView({ block: "center" });
}

function open(input) {
  if (state.input === input && state.pop) return;
  close();
  state.input = input;
  state.typed = false;
  const pop = document.createElement("div");
  pop.className = "combo-pop";
  pop.id = `combo-${++seq}`;
  pop.setAttribute("role", "listbox");
  state.pop = pop;
  input.setAttribute("aria-controls", pop.id);
  input.setAttribute("aria-expanded", "true");
  document.body.append(pop);
  place();
  render();
}

function choose(value) {
  const input = state.input;
  if (!input) return;
  close();
  input.value = value;
  state.dispatching = true;
  try {
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  } finally {
    state.dispatching = false;
  }
}

/** Turn every list-backed input on the page into this picker, now and as editors draw new ones. */
export function installCombos(doc = document) {
  const isCombo = (el) => el && el.tagName === "INPUT" && (el.dataset?.combo || el.hasAttribute("list"));
  doc.addEventListener("focusin", (e) => {
    if (!isCombo(e.target)) return;
    enhance(e.target);
    open(e.target);
  });
  doc.addEventListener("mousedown", (e) => {
    if (isCombo(e.target)) {
      enhance(e.target);
      if (state.input !== e.target) open(e.target);
      else if (!state.pop) open(e.target);
      return;
    }
    if (state.pop && !state.pop.contains(e.target)) close();
  });
  doc.addEventListener("focusout", (e) => {
    if (e.target === state.input) setTimeout(() => { if (document.activeElement !== state.input) close(); }, 0);
  });
  doc.addEventListener("input", (e) => {
    if (state.dispatching || !isCombo(e.target)) return;
    if (state.input !== e.target) open(e.target);
    state.typed = true;
    render();
  });
  doc.addEventListener("keydown", (e) => {
    const input = e.target;
    if (!isCombo(input)) return;
    enhance(input);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!state.pop || state.input !== input) { open(input); return; }
      const n = Math.min(state.items.length, MAX_SHOWN);
      if (!n) return;
      const next = e.key === "ArrowDown" ? (state.active + 1) % n : (state.active <= 0 ? n - 1 : state.active - 1);
      setActive(next);
    } else if (e.key === "Enter" && state.pop && state.active >= 0) {
      e.preventDefault();
      choose(state.items[state.active].value);
    } else if (e.key === "Escape" && state.pop) {
      e.preventDefault();
      close();
    } else if (e.key === "Tab") {
      close();
    }
  });
  window.addEventListener("resize", () => place());
  window.addEventListener("scroll", () => place(), true);
}
