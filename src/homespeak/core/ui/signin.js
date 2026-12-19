// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The sign-in page: supports optional OIDC SSO and the local admin password form.
const form = document.getElementById("signin");
const pw = document.getElementById("pw");
const err = document.getElementById("err");
const go = document.getElementById("go");
const oidcGo = document.getElementById("oidc-go");

function show(msg) {
  if (!err) return;
  err.textContent = msg;
  err.hidden = !msg;
}

function safeNext(raw) {
  if (!raw || !raw.startsWith("/") || raw.startsWith("//") || raw.includes("\\")) return "";
  if (raw === "/signin" || raw.startsWith("/signin/") || raw.startsWith("/auth/oidc")) return "";
  return raw;
}

if (oidcGo && location.hash) {
  const cur = oidcGo.getAttribute("href") || "auth/oidc/login";
  if (!cur.includes("?next=")) {
    oidcGo.setAttribute("href", `auth/oidc/login?next=${encodeURIComponent("/" + location.hash)}`);
  }
}

fetch("api/me", { credentials: "same-origin" }).then((r) => r.json()).then((me) => {
  if (me.user) {
    const nxt = safeNext(new URLSearchParams(location.search).get("next"));
    location.replace(nxt || ("./" + location.hash));
  } else if (!me.password_set && !(me.oidc && me.oidc.enabled)) {
    const locked = document.getElementById("locked");
    if (locked) locked.hidden = false;
    if (pw) pw.disabled = true;
    if (go) go.disabled = true;
  }
}).catch(() => {});

if (form) {
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!pw.value) { show("Enter the password."); pw.focus(); return; }
    go.disabled = true; go.textContent = "Signing in…"; show("");
    try {
      const r = await fetch("api/login", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-Homespeak": "1" },
        body: JSON.stringify({ password: pw.value }),
      });
      if (r.ok) {
        const nxt = safeNext(new URLSearchParams(location.search).get("next"));
        location.replace(nxt || ("./" + location.hash));
        return;
      }
      show((await r.text()) || r.statusText);
      pw.select();
    } catch { show("The server didn't answer. Check the connection and try again."); }
    go.disabled = false; go.textContent = "Sign in";
  });
}
