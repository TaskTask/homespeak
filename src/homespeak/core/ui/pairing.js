// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Pairing on the Devices page (docs/screen-protocol-2-only.md, step 1): devices waiting to pair, with Approve and
// Reject, and each device's paired tokens on its editor page, with Revoke. Only a signed-in person reaches these
// (the API refuses every API token under /api/pairing).

const POLL_MS = 4000;

function ago(ts) {
  if (!ts) return "never";
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

// Hardware that says which model it is in its pair hello (docs/protocol.md, Pairing): its name, and whether it shows
// the code or says it through its speaker.
const MODELS = {
  satellite1: { noun: "Satellite1", says: true },
  "voice-pe": { noun: "Voice PE", says: true },
  "voice-pe-8mb": { noun: "Voice PE", says: true },
};

// What a pairing device is, in words: a nightstand has both a voice and a screen.
function kindNoun(kind, model) {
  if (MODELS[model]) return MODELS[model].noun;
  return kind === "both" ? "nightstand" : kind === "display" ? "screen" : "voice device";
}

function kindDoes(kind) {
  return kind === "both" ? "It will listen and talk, and show pages." : kind === "display" ? "It will show pages."
    : "It will listen and talk.";
}

const spacedCode = (code) => (code.length === 6 ? `${code.slice(0, 3)} ${code.slice(3)}` : code);

// ------------------------------------------------------------------ approve dialog
function openApproveDialog({ h, api, toast, req, pin, devices, areasInfo, renderAreaControl, onDone }) {
  const dlg = document.getElementById("dialog");
  const noun = kindNoun(req.kind, req.model);
  // a device's ID is its hardware id (req.hw), never typed: it names the slots it pairs for. A device whose slot
  // already is that id (pairing again) is the default target.
  const mine = devices.find((d) => (d.voice && d.voice.id === req.hw)
    || (d.display && (d.display.screen_id === req.hw || d.display.disabled_screen === req.hw)) || d.id === req.hw);
  let target = mine ? mine.id : "";       // "" = a new device
  let name = req.name && req.name !== req.hw ? req.name : "";
  let area = "";
  const voiceOn = req.kind === "voice" || req.kind === "both";
  const displayOn = req.kind === "display" || req.kind === "both";

  const errEl = h("p", { class: "signin-err", role: "alert", hidden: true });
  const nameInp = h("input", {
    id: "pair-name",
    value: name,
    placeholder: `e.g. Guest room ${noun}`,
    oninput: (e) => { name = e.target.value; },
  });
  const newFields = h("div", { hidden: !!target },
    h("label", { for: "pair-name" }, "Name"), nameInp);
  const areaHint = h("p", { class: "hint", hidden: !target }, "Leave it empty to keep the room it has.");
  const slotNote = h("p", { class: "hint" });
  function drawSlotNote() {
    const dev = devices.find((d) => d.id === target);
    newFields.hidden = !!dev;
    areaHint.hidden = !dev;
    if (!dev) { slotNote.textContent = ""; return; }
    slotNote.textContent = mine && mine.id === dev.id
      ? `This hardware already is ${dev.name || dev.id}: adding it again gives it a new key, and the old one stops working.`
      : `It takes over as ${dev.name || dev.id}, keeping its pages and settings. If other hardware is ${dev.name || dev.id} now, you'll be asked before it's cut off.`;
  }
  const targetSel = h("select", {
    id: "pair-into",
    onchange: (e) => { target = e.target.value; drawSlotNote(); },
  },
  h("option", { value: "" }, `A new ${noun}`),
  ...devices.map((d) => h("option", { value: d.id, selected: d.id === target }, `${d.name || d.id} (keeps its pages and settings)`)));
  drawSlotNote();

  let replaceArmed = false;
  const okLabel = `Add ${noun}`;
  const submitBtn = h("button", { class: "primary", type: "submit" }, okLabel);
  const form = h("form", {
    class: "device-modal-form",
    novalidate: true,
    onsubmit: async (e) => {
      e.preventDefault();
      errEl.hidden = true;
      submitBtn.disabled = true;
      try {
        const body = { code: req.code, voice: voiceOn, display: displayOn, area: area.trim() };
        if (target) body.device = target;
        else body.new = { name: name.trim() || req.name };
        if (replaceArmed) body.replace = true;
        const res = await api("POST", `api/pairing/${encodeURIComponent(req.id)}/approve`, body);
        dlg.close();
        toast(`Added ${name.trim() || req.name}. It connects in a moment.`);
        onDone(res.id);
      } catch (ex) {
        errEl.textContent = ex.message;
        errEl.hidden = false;
        // other hardware holds the slot: only an explicit Replace cuts it off (a DEVICE_TOKENS device can't be
        // replaced from here)
        if (ex.status === 409 && !/DEVICE_TOKENS/.test(ex.message) && !replaceArmed) {
          replaceArmed = true;
          submitBtn.textContent = `Replace it and add`;
          submitBtn.classList.add("danger", "solid");
          errEl.textContent = `${ex.message.replace(/; approve with Replace.*$/, "")}. Replacing cuts that hardware `
            + "off: its key stops working and its link closes.";
        }
      } finally {
        submitBtn.disabled = false;
      }
    },
  },
  h("h2", {}, `Add the new ${noun}`),
  h("p", {}, `Check that the ${noun} shows this code:`),
  h("p", { class: "pair-code-big", "aria-label": `code ${req.code.split("").join(" ")}` }, spacedCode(req.code)),
  pin ? h("p", { class: "hint" }, `It shows this server's pin too: ${pin}.`) : null,
  newFields,
  h("label", {}, "Room"),
  renderAreaControl({ h, value: area, areasInfo, onChange: (v) => { area = v; } }),
  areaHint,
  h("details", { class: "advanced-box", open: !!mine },
    h("summary", {}, "Replacing a broken one?"),
    h("label", { for: "pair-into" }, "Use it as"),
    targetSel,
    slotNote,
    h("p", { class: "hint" }, `${kindDoes(req.kind)} Hardware ${req.hw}${req.fw ? ` · firmware ${req.fw}` : ""} · from ${req.ip}.`)),
  errEl,
  h("div", { class: "actions end" },
    h("button", { type: "button", onclick: () => dlg.close() }, "Cancel"),
    submitBtn));

  dlg.classList.add("dialog-wide");
  dlg.replaceChildren(form);
  dlg.onclose = () => dlg.classList.remove("dialog-wide");
  dlg.onclick = (e) => { if (e.target === dlg) dlg.close(); };
  dlg.showModal();
  nameInp.focus?.();
}

// ------------------------------------------------------------------ the list page's "waiting to join" banner
export function pairingPanel({ h, api, toast, ask, devices, areasInfo, renderAreaControl, onChanged }) {
  const box = h("div", { class: "banner pairing-panel", role: "status", hidden: true });
  let lastKey = "";
  let timer = null;

  let pin = "";

  function draw(pending) {
    box.hidden = !pending.length;
    const one = pending.length === 1;
    box.replaceChildren(h("div", { class: "grow" },
      h("strong", {}, one ? `A new ${kindNoun(pending[0].kind, pending[0].model)} wants to join.` : `${pending.length} devices want to join.`),
      ...pending.map((req) => h("div", { class: "pair-request" },
        h("div", { class: "pair-request-text" },
          one ? null : h("strong", {}, `${req.name} `),
          "Code ", h("span", { class: "pair-code" }, spacedCode(req.code)),
          h("span", { class: "hint" }, ` · check the ${kindNoun(req.kind, req.model)} ${MODELS[req.model]?.says ? "says" : "shows"} the same · `
            + `expires in ${Math.max(1, Math.round(req.expires_in / 60))} min`)),
        h("div", { class: "row-actions" },
          h("button", {
            type: "button", class: "primary btn-sm",
            onclick: () => openApproveDialog({ h, api, toast, req, pin, devices, areasInfo, renderAreaControl,
                                               onDone: () => { poll(); onChanged(); } }),
          }, `Add ${kindNoun(req.kind, req.model)}…`),
          h("button", {
            type: "button", class: "btn-sm quiet",
            onclick: async () => {
              if (!await ask({ title: `Turn ${req.name} away?`, text: "It's told no and stops asking. It can ask again later.",
                               ok: "Turn away", danger: true })) return;
              try {
                await api("POST", `api/pairing/${encodeURIComponent(req.id)}/reject`, {});
                toast(`Turned ${req.name} away.`);
              } catch (ex) {
                toast(ex.message, true);
              }
              poll();
            },
          }, "Not now"))))));
  }

  async function poll() {
    if (!box.isConnected && timer) {
      clearInterval(timer);
      timer = null;
      return;
    }
    try {
      const data = await api("GET", "api/pairing");
      const pending = data.pending || [];
      pin = data.pin || "";
      // redraw only when the list changes (or every minute, for the countdown), so buttons don't jump
      const key = pending.map((r) => `${r.id}:${Math.round(r.expires_in / 60)}`).join(",");
      if (key !== lastKey) {
        lastKey = key;
        draw(pending);
      }
    } catch {
      // the page shows the voice engine's state elsewhere; nothing to add here
    }
  }

  poll();
  timer = setInterval(poll, POLL_MS);
  return box;
}

// ------------------------------------------------------------------ the editor page's paired hardware
// Hardware this device paired (Hardware & history on the device page): when, by whom, when it last connected, and
// Unpair (revokes its token: the link closes and it has to pair again).
export function pairedTokensSection({ h, api, toast, ask, deviceId }) {
  const box = h("div", { class: "paired-hw" }, h("p", { class: "muted" }, "Loading…"));

  async function load() {
    let data;
    try {
      data = await api("GET", `api/pairing/tokens?device=${encodeURIComponent(deviceId)}`);
    } catch (ex) {
      box.replaceChildren(h("p", { class: "signin-err" }, ex.message));
      return;
    }
    if (!data.engine) {
      box.replaceChildren(h("p", { class: "hint" }, "Pairing can't be shown while the voice engine isn't answering."));
      return;
    }
    const tokens = data.tokens || [];
    if (!tokens.length) {
      box.replaceChildren(h("dl", { class: "facts" }, h("dt", {}, "Set up"),
        h("dd", {}, "Not paired (set up by hand with a typed-in token, or not connected yet)")));
      return;
    }
    box.replaceChildren(...tokens.map((t) => h("div", { class: "paired-row" },
      h("dl", { class: "facts" },
        h("dt", {}, "Paired"),
        h("dd", {}, `${ago(t.created)}${t.created_by ? ` by ${t.created_by}` : ""} · last connected ${ago(t.last_used)}`,
          h("div", { class: "hint" }, [t.hw ? `hardware ${t.hw}` : "", t.fw ? `firmware ${t.fw}` : "", t.last_ip ? `from ${t.last_ip}` : ""]
            .filter(Boolean).join(" · ")))),
      h("button", {
        type: "button", class: "btn-sm",
        onclick: async () => {
          if (!await ask({ title: "Unpair this hardware?",
                           text: "Its link closes now, and it has to pair again to come back.",
                           ok: "Unpair", danger: true })) return;
          try {
            await api("DELETE", `api/pairing/tokens/${encodeURIComponent(t.id)}`);
            toast("Unpaired. It has to pair again to come back.");
          } catch (ex) {
            toast(ex.message, true);
          }
          load();
        },
      }, "Unpair this hardware"))));
  }

  load();
  return box;
}
