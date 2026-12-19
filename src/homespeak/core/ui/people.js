// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Settings > People (D55, D67): one record per person, added and changed here only (never by voice). Each person's
// voice (speaker recognition, D37) sits on their row. The Settings shell (app.js showSettings) gives an empty
// section.panel; renderPeople fills it, h2 included. The pure helpers are exported for tests/js/people.test.mjs.

export const ROLE_LABELS = { adult: "Adult", kid: "Kid", guest: "Guest" };
export const PLATFORM_LABELS = { ios: "iPhone", android: "Android" };

// A new person's key from their name: how voiceprints, calendars and cars name them, fixed once made.
export function keyFromName(name, taken = []) {
  const base = String(name || "").normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase()
    .replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 28) || "person";
  let key = /^[a-z0-9]/.test(base) ? base : `p_${base}`;
  for (let n = 2; taken.includes(key); n++) key = `${base.slice(0, 28)}_${n}`;
  return key;
}

// "a, b,  c" or "a\nb" -> ["a", "b", "c"], each once.
export function splitList(text) {
  return [...new Set(String(text || "").split(/[,\n]/).map((s) => s.trim()).filter(Boolean))];
}

// The line under a person's name: voice, sign-ins, phone, calendars, role.
export function personFacts(p, enrolled, { when = (t) => String(t), where = (via) => via } = {}) {
  const last = enrolled?.prints?.[enrolled.prints.length - 1];
  return [
    enrolled ? `Voice learned ${last ? `${when(last.at)} ${where(last.via)}` : ""}`.trim() : "Voice not learned yet",
    p.logins?.length ? `signs in as ${p.logins.join(", ")}` : "",
    p.phone?.notify ? `phone: ${PLATFORM_LABELS[p.phone.platform] || p.phone.platform}` : "no phone",
    p.calendars?.length ? `owns ${p.calendars.join(", ")}` : "",
    p.role && p.role !== "adult" ? ROLE_LABELS[p.role] || p.role : "",
  ].filter(Boolean).join(" · ");
}

// What the form sends to PUT api/settings/people/<key>.
export function personBody({ say, aliases, role, notify, platform, logins }) {
  return { say: String(say || "").trim(), aliases: splitList(aliases), role: role || "adult",
           phone: { notify: String(notify || "").trim(), platform: platform || "ios" }, logins: splitList(logins) };
}

const when = (t) => new Date(t * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
const where = (via) => (via.startsWith("voice:") ? `on ${via.slice(6)}` : "on this page");

export async function renderPeople(box, ui) {
  const { h, api } = ui;
  const [people, voices] = await Promise.all([
    api("GET", "api/settings/people"),
    api("GET", "api/settings/voices").catch(() => null),        // the voice engine down: people still show
  ]);
  const enrolled = Object.fromEntries((voices?.enrolled || []).map((p) => [p.person, p]));
  const again = () => renderPeople(box, ui).catch((x) => ui.toast(x.message, true));
  const rows = people.people.map((p) => {
    const e = enrolled[p.key];
    return h("div", { class: "person" },
      h("span", { class: "avatar", "aria-hidden": "true" }, (p.say || p.key).charAt(0).toUpperCase()),
      h("div", {}, h("strong", {}, p.say), h("div", { class: "hint" }, personFacts(p, e, { when, where }))),
      h("div", { class: "person-actions" },
        h("button", { type: "button", onclick: () => editPerson(box, ui, people, p) }, "Edit"),
        voices ? h("button", { type: "button", class: e ? "" : "primary", disabled: !voices.available,
                               onclick: () => enrollVoice(box, ui, voices, p.key, p.say) }, e ? "Learn again" : "Learn voice") : null,
        e ? h("button", { type: "button", class: "quiet danger", onclick: async () => {
          if (!(await ui.ask({ title: `Forget ${p.say}'s voice?`, text: "Their voiceprints are deleted from the server now. \"My phone\" from them asks whose again.", ok: "Forget", danger: true }))) return;
          try { await api("DELETE", `api/settings/voices/${encodeURIComponent(p.key)}`); ui.toast(`Forgot ${p.say}'s voice.`); again(); } catch (x) { ui.toast(x.message, true); }
        } }, "Forget voice") : null));
  });
  // voiceprints under a key that isn't one of the people (learned before People, or the person was removed)
  const known = new Set(people.people.map((p) => p.key));
  for (const [key, e] of Object.entries(enrolled)) {
    if (known.has(key)) continue;
    rows.push(h("div", { class: "person" },
      h("span", { class: "avatar", "aria-hidden": "true" }, key.charAt(0).toUpperCase()),
      h("div", {}, h("strong", {}, key), h("div", { class: "hint" }, `${personFacts({}, e, { when, where }).split(" · ")[0]} · not one of the people`)),
      h("div", { class: "person-actions" },
        h("button", { type: "button", onclick: () => editPerson(box, ui, people, null, key) }, "Add to people"),
        h("button", { type: "button", class: "quiet danger", onclick: async () => {
          if (!(await ui.ask({ title: `Forget ${key}'s voice?`, text: "Their voiceprints are deleted from the server now.", ok: "Forget", danger: true }))) return;
          try { await api("DELETE", `api/settings/voices/${encodeURIComponent(key)}`); ui.toast(`Forgot ${key}'s voice.`); again(); } catch (x) { ui.toast(x.message, true); }
        } }, "Forget voice"))));
  }
  box.replaceChildren(h("h2", {}, "People"),
    h("p", { class: "hint" }, "Who lives here. Homespeak knows who's talking by voice at a nightstand, and by sign-in on this page, so \"my phone\" means the right phone, and a private calendar is read only to its owner."),
    !voices ? h("p", {}, h("span", { class: "dot warn" }), "The voice engine isn't answering, so voices can't be shown or learned right now.")
      : voices.available ? null : h("p", {}, h("span", { class: "dot warn" }), `Voices can't be learned right now: ${voices.why || "the speaker model isn't loaded"}.`),
    rows.length ? h("div", { class: "people" }, ...rows) : h("p", { class: "hint" }, "Nobody is set up yet."),
    h("p", {}, h("button", { type: "button", class: "primary", onclick: () => editPerson(box, ui, people, null) }, "Add a person")),
    h("p", { class: "hint" }, "Voices are kept as numbers, never recordings, and never unlock, open or allow anything. Saying \"learn my voice\" to a nightstand works too, and matches its microphone best."));
}

function editPerson(box, ui, people, p, fromVoice = "") {
  const { h, api } = ui;
  const isNew = !p;
  const taken = people.people.map((x) => x.key);
  const field = (id, label, input, hint) => [h("label", { for: id }, label), input, hint ? h("p", { class: "hint" }, hint) : null];
  const fromName = fromVoice ? fromVoice.charAt(0).toUpperCase() + fromVoice.slice(1) : "";
  const say = h("input", { id: "pp-say", value: p?.say || fromName, autocomplete: "off", required: true, maxlength: "40" });
  const key = h("input", { id: "pp-key", value: p?.key || fromVoice, autocomplete: "off", spellcheck: "false",
                           disabled: !isNew || !!fromVoice, pattern: "[a-z0-9][a-z0-9_\\-]{0,31}", maxlength: "32" });
  let keyTouched = !isNew || !!fromVoice;
  key.addEventListener("input", () => { keyTouched = true; });
  say.addEventListener("input", () => { if (!keyTouched) key.value = keyFromName(say.value, taken); });
  const aliases = h("input", { id: "pp-aliases", value: (p?.aliases || []).join(", "), autocomplete: "off" });
  const role = h("select", { id: "pp-role" }, ...people.roles.map((r) => h("option", { value: r, selected: (p?.role || "adult") === r }, ROLE_LABELS[r] || r)));
  const notify = h("input", { id: "pp-notify", value: p?.phone?.notify || "", autocomplete: "off", spellcheck: "false", placeholder: "mobile_app_my_phone" });
  const platform = h("select", { id: "pp-platform", "aria-label": "Phone type" },
    ...people.platforms.map((x) => h("option", { value: x, selected: (p?.phone?.platform || "ios") === x }, PLATFORM_LABELS[x] || x)));
  const logins = h("input", { id: "pp-logins", value: (p?.logins || []).join(", "), autocomplete: "off", spellcheck: "false" });
  const status = h("p", { class: "hint", role: "status" });
  const save = h("button", { type: "submit", class: "primary" }, isNew ? "Add" : "Save");
  const form = h("form", { class: "person-form", onsubmit: async (ev) => {
    ev.preventDefault();
    const k = isNew ? (key.value.trim() || keyFromName(say.value, taken)) : p.key;
    if (isNew && taken.includes(k)) { status.textContent = `There's already someone called ${k}.`; return; }
    save.disabled = true; status.textContent = "Saving…";
    try {
      const res = await api("PUT", `api/settings/people/${encodeURIComponent(k)}`,
                            personBody({ say: say.value, aliases: aliases.value, role: role.value, notify: notify.value,
                                         platform: platform.value, logins: logins.value }));
      ui.toast(ui.reloadNote ? ui.reloadNote(res) : "Saved.");
      renderPeople(box, ui).catch((x) => ui.toast(x.message, true));
    } catch (x) { status.textContent = x.message; save.disabled = false; }
  } },
    ...field("pp-say", "Name", say, "How Homespeak says it and addresses them."),
    ...(isNew ? field("pp-key", "Short ID", key, "Links their voice, calendars and cars. Made from the name; it can't change later.") : []),
    ...field("pp-aliases", "Other names", aliases, "What else people call them, separated by commas (\"send it to Dad\")."),
    ...field("pp-role", "Role", role, "Kids and guests will get fewer things once permissions are built. Nothing is limited by role yet."),
    h("label", { for: "pp-notify" }, "Phone"),
    h("div", { class: "key-row" }, notify, platform),
    h("p", { class: "hint" }, "Home Assistant's notify service for their phone's companion app, without notify. in front. Leave it empty if they have no phone set up: \"send that to my phone\" then says so."),
    ...field("pp-logins", "Signs in as", logins, "The sign-in name or email that is this person, separated by commas. Signed in on this page as one of these counts as them being here, for their own calendars. Empty: no sign-in is them."),
    status,
    h("div", { class: "form-actions" }, save,
      h("button", { type: "button", onclick: () => renderPeople(box, ui).catch((x) => ui.toast(x.message, true)) }, "Cancel"),
      isNew ? null : h("button", { type: "button", class: "quiet danger", disabled: !!p.calendars?.length,
        title: p.calendars?.length ? `${p.say} owns ${p.calendars.join(", ")}; give it another owner first.` : null,
        onclick: async () => {
          if (!(await ui.ask({ title: `Remove ${p.say}?`, text: "They're taken off the household. Their voiceprints stay until you forget them.", ok: "Remove", danger: true }))) return;
          try {
            await api("DELETE", `api/settings/people/${encodeURIComponent(p.key)}`);
            ui.toast(`Removed ${p.say}.`); renderPeople(box, ui).catch((x) => ui.toast(x.message, true));
          } catch (x) { status.textContent = x.message; }
        } }, "Remove")),
    p?.calendars?.length ? h("p", { class: "hint" }, `${p.say} owns ${p.calendars.join(", ")}, so they can't be removed until it has another owner.`) : null);
  box.replaceChildren(h("h2", {}, isNew ? "Add a person" : p.say), form);
  say.focus();
}

function enrollVoice(box, ui, v, person, say) {
  const { h } = ui;
  const clips = [];
  const step = h("p", {}), phrase = h("blockquote", {}), status = h("p", { class: "hint" });
  const back = () => renderPeople(box, ui).catch((x) => ui.toast(x.message, true));
  const mic = ui.micButton(async (pcm) => {
    if (pcm.byteLength < 16000 * 2 * 1.2) { status.textContent = "That was short. Tap the mic and read the whole sentence."; return; }
    clips.push(pcm.byteLength > 16000 * 2 * 9 ? pcm.slice(0, 16000 * 2 * 9) : pcm);
    if (clips.length < v.needed) { show(); return; }
    mic.disabled = true; status.textContent = "Saving…";
    const body = new Uint8Array(clips.reduce((n, c) => n + c.byteLength, 0));
    let at = 0; for (const c of clips) { body.set(new Uint8Array(c), at); at += c.byteLength; }
    try {
      const r = await fetch(`api/settings/voices/${encodeURIComponent(person)}/enroll?clips=${clips.map((c) => c.byteLength).join(",")}`, {
        method: "POST", credentials: "same-origin", body,
        headers: { "Content-Type": "application/octet-stream", "X-Homespeak": "1", "X-CSRF-Token": ui.csrf() } });
      const d = await r.json().catch(() => ({ ok: false, error: r.statusText }));
      if (!d.ok) throw new Error({ too_few: "Not enough clear speech. Try again somewhere quieter.",
        inconsistent: "Those didn't sound like one voice. Try again.", sounds_like: `That sounds like ${d.other}, who is already enrolled.`,
        off: "The speaker model isn't loaded." }[d.reason] || d.error || "It wasn't saved.");
      ui.toast(`Saved ${say}'s voice.`); back();
    } catch (x) { status.textContent = x.message; clips.length = 0; mic.disabled = false; show(); }
  });
  const show = () => { step.textContent = `Phrase ${clips.length + 1} of ${v.needed}: tap the mic and read it aloud. It stops when you do.`; phrase.textContent = v.phrases[clips.length]; status.textContent = ""; };
  show();
  box.replaceChildren(h("h2", {}, `Learn ${say}'s voice`), step, phrase, h("div", { class: "voice-rec" }, mic, h("button", { onclick: () => { mic.cancel(); back(); } }, "Cancel")), status,
    h("p", { class: "hint" }, "The recordings are turned into a voiceprint on the server and then dropped. Enroll on the device you'll talk to: this page for the Talk tab on this phone or computer, \"learn my voice\" at a nightstand for that nightstand. Each place keeps its own voiceprint."));
}
