// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Settings > MCP servers (src/homespeak/core/ui/mcp.js): what the form saves.
import assert from "node:assert/strict";
import { test } from "node:test";
import { allowText, mcpBody, parseAllow } from "../../src/homespeak/core/ui/mcp.js";

test("tools per agent: one line each, commas or spaces, repeats merged", () => {
  assert.deepEqual(parseAllow("rocky: a, b\n\ndefault: c d\nrocky: b e"), { rocky: ["a", "b", "e"], default: ["c", "d"] });
  assert.deepEqual(parseAllow("rocky:"), {});
  assert.throws(() => parseAllow("just_a_tool"), /needs an agent/);
  assert.equal(allowText({ rocky: ["a", "b"], default: ["c"] }), "rocky: a, b\ndefault: c");
});

test("the body leaves out what wasn't typed, so an empty token keeps the saved one", () => {
  assert.deepEqual(mcpBody({ url: " https://x.example/mcp ", say: "", allow: "default: a", writes: "", token: "" }),
    { url: "https://x.example/mcp", agents: { default: ["a"] } });
  assert.deepEqual(mcpBody({ url: "https://x.example/mcp", say: " the box ", allow: "", writes: "add, remove", token: " t " }),
    { url: "https://x.example/mcp", agents: {}, say: "the box", writes: ["add", "remove"], token: "t" });
});
