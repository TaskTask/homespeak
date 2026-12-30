// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Run evals on an agent's page (#2, D150): the text eval set against what's saved, with live answers through
// OpenRouter (a few cents). Each run's report is linked next to the history entry for the save it ran against.
// core/evals_api.py does the work: one run at a time, for any agent.

const POLL_MS = 5000;

// "352/366 passed, 2 must-pass failed, $0.14"
export function runText(r) {
  const parts = [`${r.passed ?? 0}/${r.ran ?? 0} passed`];
  const mp = (r.must_pass_failed || []).length;
  if (mp) parts.push(`${mp} must-pass failed`);
  if (r.skipped) parts.push(`${r.skipped} skipped`);
  if (typeof r.cost_usd === "number") parts.push(`$${r.cost_usd.toFixed(2)}`);
  return parts.join(", ");
}

// The runs of one save, newest first: history id -> [run].
export function runsBySave(runs) {
  const out = new Map();
  for (const r of runs || []) {
    if (!r.history) continue;
    if (!out.has(r.history)) out.set(r.history, []);
    out.get(r.history).push(r);
  }
  return out;
}

function reportLink(h, r) {
  const bad = (r.must_pass_failed || []).length > 0;
  // stopPropagation: in a history entry's summary, opening the report mustn't also open or close the diff
  return h("a", { href: r.report, target: "_blank", rel: "noopener", class: `eval-run${bad ? " bad" : ""}`,
                  onclick: (e) => e.stopPropagation() }, `Evals: ${runText(r)}`);
}

// The panel: a Run evals button, what's going on, the latest run. `justSaved` makes it the next thing to do.
// `onRuns(runs)` is told the runs each time they're read, so the history can show them beside its entries.
export function mountAgentEvals({ h, api, toast, name, justSaved = false, onRuns = () => {} }) {
  const status = h("p", { class: "hint", role: "status", "aria-live": "polite" });
  const latest = h("p", {});
  const btn = h("button", { type: "button", class: justSaved ? "primary" : "" }, "Run evals");
  const el = h("div", { class: "panel agent-evals" },
    h("h2", {}, "Evals"),
    h("p", { class: "hint" }, justSaved
      ? "Saved. Run the evals to check this save: every text case, answered live through OpenRouter. It takes a few minutes and costs a few cents."
      : "Runs every text eval case against what's saved, answered live through OpenRouter in the evals' own pretend house. It takes a few minutes and costs a few cents."),
    h("div", { class: "actions" }, btn), status, latest);
  let timer = null;

  const show = (d) => {
    const mine = d.running && d.running.agent === name;
    btn.disabled = !!d.running || !d.key;
    if (!d.key) status.textContent = "Needs an OpenRouter key (Integrations).";
    else if (mine) status.textContent = `Running since ${new Date(d.running.started * 1000).toLocaleTimeString()}…`;
    else if (d.running) status.textContent = `Evals for ${d.running.agent} are running; one run at a time.`;
    else if (d.failed) status.textContent = `The last run didn't finish: ${d.failed.error}`;
    else status.textContent = "";
    status.classList.toggle("bad", !d.running && !!d.failed);
    latest.replaceChildren(...(d.runs && d.runs.length ? [h("span", { class: "muted" }, "Latest: "), reportLink(h, d.runs[0])] : []));
    onRuns(d.runs || []);
    clearTimeout(timer);
    if (d.running) timer = setTimeout(() => { if (el.isConnected) refresh(); }, POLL_MS);    // gone: the page moved on
  };
  const refresh = async () => {
    try { show(await api("GET", `api/agents/${encodeURIComponent(name)}/evals`)); }
    catch (x) {
      status.textContent = x.message;
      clearTimeout(timer);           // a blip while a run is going: keep asking
      if (x.message !== "sign in") timer = setTimeout(() => { if (el.isConnected) refresh(); }, POLL_MS * 2);
    }
  };
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      await api("POST", `api/agents/${encodeURIComponent(name)}/evals`);
      toast("Evals started. The report shows here and in the history when they finish.");
    } catch (x) { toast(x.message, true); }
    refresh();
  });
  refresh();
  return el;
}

// Beside each history entry: the evals run against that save. decorate(entry) gives the slot loadHistory puts in
// the entry's summary; fill(runs) puts the runs in, whichever of the two comes first.
export function historyEvals(h) {
  const slots = new Map();
  let bySave = new Map();
  const put = (id, slot) => slot.replaceChildren(...(bySave.get(id) || []).slice(0, 1).map((r) => [" · ", reportLink(h, r)]).flat());
  return {
    decorate(e) { const slot = h("span", { class: "eval-slot" }); slots.set(e.id, slot); put(e.id, slot); return slot; },
    fill(runs) { bySave = runsBySave(runs); for (const [id, slot] of slots) put(id, slot); },
  };
}
