// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The page's sections (#141): the bar's Reports holds Conversations, Cost and Monthly, and Settings holds the
// house's settings and Agents (agents aren't changed often). The old addresses (#conversations, #agents) stay the
// pages' addresses, so links and bookmarks keep working; the bar under the header lists a section's pages.

export const SECTIONS = {
  reports: [["conversations", "#conversations", "Conversations"], ["cost", "#reports/cost", "Cost"],
    ["monthly", "#reports/monthly", "Monthly"]],
  settings: [["general", "#settings", "General"], ["agents", "#agents", "Agents"]],
};

// Which section and page an address (its tab and the rest after the first "/") is.
export function sectionOf(tab, sub = "") {
  if (tab === "conversations") return { section: "reports", page: "conversations" };
  if (tab === "reports") return { section: "reports", page: sub === "monthly" ? "monthly" : "cost" };
  if (tab === "agents") return { section: "settings", page: "agents" };
  if (tab === "settings") return { section: "settings", page: sub === "" ? "general" : "" };
  return { section: tab || "talk", page: "" };
}

// Fill the bar under the header with the section's pages, the current one marked; hidden for a section of one page.
export function renderSubnav(el, h, where) {
  const pages = SECTIONS[where.section];
  el.hidden = !pages;
  if (!pages) { el.replaceChildren(); return; }
  el.replaceChildren(...pages.map(([key, href, text]) => h("a", {
    href, class: key === where.page ? "on" : "", "aria-current": key === where.page ? "page" : null,
  }, text)));
}
