// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Unsaved changes, page-wide: each editor says when it has some (by a key of its own), and the browser asks before
// the page is closed or reloaded while any are left. Editors show it inline (a small "Unsaved changes" beside an
// enabled Save), never as a bar over the page.

const pending = new Set();

export function setUnsaved(key, on) {
  if (on) pending.add(key);
  else pending.delete(key);
}

export function anyUnsaved(prefix = "") {
  return [...pending].some((k) => k.startsWith(prefix));
}

export function clearUnsaved(prefix = "") {
  for (const k of [...pending]) if (k.startsWith(prefix)) pending.delete(k);
}

if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  window.addEventListener("beforeunload", (e) => {
    if (!pending.size) return;
    e.preventDefault();
    e.returnValue = "";   // the browser shows its own "Leave site? Changes you made may not be saved."
  });
}

/**
 * The inline save controls: "Unsaved changes" (shown only after a change), Discard (likewise) and Save (enabled
 * only after a change). `controls.set(dirty)` updates every copy made by `controls.render()`.
 */
export function saveControls({ h, onSave, onDiscard, saveLabel = "Save" }) {
  let dirty = false;
  const copies = [];
  function apply(c) {
    c.note.hidden = !dirty;
    if (c.discard) c.discard.hidden = !dirty;
    c.save.disabled = !dirty;
    c.save.classList?.toggle("primary", dirty);
  }
  return {
    get dirty() { return dirty; },
    set(next) {
      dirty = !!next;
      // copies from earlier draws that are off the page now are dropped
      for (let i = copies.length - 1; i >= 0; i -= 1) if (copies[i].box.isConnected === false) copies.splice(i, 1);
      for (const c of copies) apply(c);
    },
    busy(on) {
      for (const c of copies) c.save.disabled = on || !dirty;
    },
    render(extraClass = "") {
      const note = h("span", { class: "unsaved-note", role: "status" }, "Unsaved changes");
      const discard = onDiscard ? h("button", { type: "button", class: "quiet btn-sm", onclick: onDiscard }, "Discard") : null;
      const save = h("button", { type: "button", "data-save-btn": "1", onclick: onSave }, saveLabel);
      const box = h("div", { class: `save-controls ${extraClass}`.trim(), "data-save-controls": "1" }, note, discard, save);
      const c = { box, note, discard, save };
      copies.push(c);
      apply(c);
      return box;
    },
  };
}
