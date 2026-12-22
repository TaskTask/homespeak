// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Settings > MCP servers (#84): the remote MCP servers agents may call. A minimal section: each server with its
// URL and the tools each agent may use, and a form to add or change one (streamable HTTP only; the token is
// write-only). "List its tools" asks the server what it has, to pick from. The server side is core/mcp_api.py.

// "rocky: search_recipes, get_recipe" lines into {rocky: ["search_recipes", "get_recipe"]}.
export function parseAllow(text) {
  const out = {};
  for (const line of String(text || "").split("\n")) {
    const at = line.indexOf(":");
    if (at < 0) { if (line.trim()) throw new Error(`"${line.trim()}" needs an agent, a colon, then tools`); continue; }
    const agent = line.slice(0, at).trim();
    const tools = line.slice(at + 1).split(/[,\s]+/).map((t) => t.trim()).filter(Boolean);
    if (!agent) throw new Error("each line starts with an agent's name");
    if (tools.length) out[agent] = [...new Set([...(out[agent] || []), ...tools])];
  }
  return out;
}

export function allowText(agents) {
  return Object.entries(agents || {}).map(([a, t]) => `${a}: ${t.join(", ")}`).join("\n");
}

// The PUT body from the form's values; an empty token keeps the saved one.
export function mcpBody({ url, say, allow, writes, token }) {
  const body = { url: String(url || "").trim(), agents: parseAllow(allow) };
  if (String(say || "").trim()) body.say = say.trim();
  const w = String(writes || "").split(/[,\s]+/).filter(Boolean);
  if (w.length) body.writes = w;
  if (String(token || "").trim()) body.token = token.trim();
  return body;
}

export async function renderMcp(box, { h, api, toast }) {
  const d = await api("GET", "api/settings/mcp");
  const reload = () => renderMcp(box, { h, api, toast }).catch((x) => toast(x.message, true));
  const key = h("input", { id: "mcp-key", placeholder: "recipes", "aria-label": "Name", autocomplete: "off" });
  const url = h("input", { id: "mcp-url", type: "url", placeholder: "https://mcp.example.com/mcp", "aria-label": "URL" });
  const say = h("input", { id: "mcp-say", placeholder: "the recipe box (optional)", "aria-label": "Spoken name" });
  const token = h("input", { id: "mcp-token", type: "password", autocomplete: "new-password", "aria-label": "Token",
    placeholder: "Bearer token, if it needs one" });
  const allow = h("textarea", { id: "mcp-allow", rows: 3, "aria-label": "Tools per agent",
    placeholder: `${d.agents[0] || "default"}: search_recipes, get_recipe` });
  const writes = h("input", { id: "mcp-writes", placeholder: "none (read-only)", "aria-label": "Tools that change something" });
  const listed = h("p", { class: "hint" });
  const edit = (s) => {
    key.value = s.key; url.value = s.url; say.value = s.say; allow.value = allowText(s.agents);
    writes.value = (s.writes || []).join(", "); token.value = "";
    token.placeholder = s.token ? "Saved · paste a new one to replace it" : "Bearer token, if it needs one";
  };
  const list = h("button", { type: "button", class: "btn", onclick: async () => {
    list.disabled = true;
    try {
      const r = await api("POST", "api/settings/mcp/tools", { url: url.value, key: key.value, token: token.value });
      listed.textContent = r.tools.length
        ? "It lists: " + r.tools.map((t) => `${t.name}${t.read_only ? "" : " (changes things)"}`).join(", ")
        : "It lists no tools.";
    } catch (x) { listed.textContent = x.message; } finally { list.disabled = false; }
  } }, "List its tools");
  const save = h("button", { type: "button", class: "btn primary", onclick: async () => {
    save.disabled = true;
    try {
      if (!/^[a-z0-9_]{1,24}$/.test(key.value.trim())) throw new Error("A name is a-z, 0-9 and _, up to 24 characters.");
      await api("PUT", `api/settings/mcp/${encodeURIComponent(key.value.trim())}`,
        mcpBody({ url: url.value, say: say.value, allow: allow.value, writes: writes.value, token: token.value }));
      toast("Saved. The voice engine picks it up after the conversation under way.");
      reload();
    } catch (x) { toast(x.message, true); } finally { save.disabled = false; }
  } }, "Save server");
  const rows = d.servers.map((s) => h("div", { class: "dev-row" },
    h("span", { class: "dev-text" }, h("strong", {}, s.say), " ",
      h("span", { class: "hint" }, `${s.url} · ${Object.keys(s.agents).length ? allowText(s.agents).replace(/\n/g, "; ") : "no agent may use it"}`
        + (s.writes.length ? ` · changes: ${s.writes.join(", ")}` : "") + (s.token ? " · token saved" : ""))),
    h("button", { type: "button", class: "btn quiet", onclick: () => edit(s) }, "Edit"),
    h("button", { type: "button", class: "btn quiet", onclick: async () => {
      if (!confirm(`Remove ${s.say} and its token?`)) return;
      try { await api("DELETE", `api/settings/mcp/${encodeURIComponent(s.key)}`); toast("Removed."); reload(); }
      catch (x) { toast(x.message, true); }
    } }, "Remove")));
  box.replaceChildren(
    h("h2", {}, "MCP servers"),
    h("p", { class: "hint" }, "Remote tools agents may call (streamable HTTP only). Only people the house knows can use them, "
      + "never guests or unknown voices. Their answers are treated like web results. Tools are read-only unless listed "
      + "under \"Changes things\", and those ask for a spoken yes each time."),
    rows.length ? h("div", { class: "dev-list" }, rows) : h("p", { class: "hint" }, "None yet."),
    h("h3", {}, "Add or change a server"),
    h("label", { for: "mcp-key" }, "Name"), key,
    h("label", { for: "mcp-url" }, "URL"), url,
    h("label", { for: "mcp-say" }, "Spoken name"), say,
    h("label", { for: "mcp-token" }, "Token"), token,
    h("label", { for: "mcp-allow" }, `Tools per agent (one line each; agents: ${d.agents.join(", ")})`), allow,
    h("label", { for: "mcp-writes" }, "Changes things (each needs a spoken yes)"), writes,
    h("div", { class: "actions" }, save, list), listed);
}
