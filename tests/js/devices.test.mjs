// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The Devices list's one status per device, in words (src/homespeak/core/ui/devices.js). Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";
import { agentLabel, deviceStatus, whatItDoes } from "../../src/homespeak/core/ui/devices.js";

const dev = (voice, display) => ({ voice: { enabled: false, ...voice }, display: { enabled: false, ...display } });

test("one status, the worst thing about the device", () => {
  assert.deepEqual(deviceStatus(dev({ enabled: true, connected: true }, { enabled: true, active: true, online: true })),
    { cls: "ok", text: "Online" });
  assert.equal(deviceStatus(dev({ enabled: true, connected: true, busy: true }, {})).text, "Talking now");
  assert.equal(deviceStatus(dev({ enabled: true, connected: false }, { enabled: true, active: true, online: true })).text,
    "Screen online, voice offline");
  assert.equal(deviceStatus(dev({ enabled: true, connected: true }, { enabled: true, active: true, online: false })).text,
    "Voice online, screen offline");
  assert.equal(deviceStatus(dev({ enabled: true, connected: false }, {})).text, "Offline");
  assert.equal(deviceStatus(dev({}, { enabled: true, active: false, online: true })).cls, "attn");
  assert.match(deviceStatus(dev({}, { enabled: true, active: true, error: "bad yaml" })).text, /error/);
  assert.equal(deviceStatus(dev({}, {})).text, "Nothing turned on");
});

test("a device in test mode says so where its voice is online (D155)", () => {
  const soon = Date.now() / 1000 + 600;
  assert.equal(deviceStatus(dev({ enabled: true, connected: true, test_mode_until: soon }, {})).text,
    "Online · test mode (local speech)");
  assert.equal(deviceStatus(dev({ enabled: true, connected: true, test_mode_until: soon },
    { enabled: true, active: true, online: false })).text, "Voice online, screen offline · test mode (local speech)");
  assert.equal(deviceStatus(dev({ enabled: true, connected: true, test_mode_until: Date.now() / 1000 - 1 }, {})).text,
    "Online");
});

test("what it does and who answers, in plain words", () => {
  assert.equal(whatItDoes(dev({ enabled: true }, { enabled: true })), "Voice and screen");
  assert.equal(whatItDoes(dev({ enabled: true }, {})), "Voice");
  assert.equal(whatItDoes(dev({}, { enabled: true })), "Screen");
  assert.equal(agentLabel("rocky"), "Rocky");
  assert.equal(agentLabel(""), "");
});

test("firmware against the newest release, in words", async () => {
  const { firmwareText } = await import("../../src/homespeak/core/ui/devices.js");
  const newest = { version: "1a2b3c4", built_at: "2026-12-19T20:00:00Z" };
  assert.equal(firmwareText(null), null);
  assert.equal(firmwareText({ state: "unknown", running: "" }), null);
  assert.deepEqual(firmwareText({ state: "up_to_date", running: "1a2b3c4", live: true }),
    { cls: "ok", text: "1a2b3c4 · up to date", update: false });
  const up = firmwareText({ state: "update_available", running: "9a567cc", live: true, newest, behind: 12 });
  assert.equal(up.text, "9a567cc · newer firmware: 1a2b3c4 (Dec 19), 12 commits newer");
  assert.ok(up.update);
  assert.equal(firmwareText({ state: "update_available", running: "9a567cc", live: true, newest, behind_builds: 1 }).text,
    "9a567cc · newer firmware: 1a2b3c4 (Dec 19), 1 release newer");
  assert.equal(firmwareText({ state: "local_build", running: "satellite1-dev", live: true, newest }).text,
    "satellite1-dev · not a release build; the newest release is 1a2b3c4 (Dec 19)");
  assert.equal(firmwareText({ state: "up_to_date", running: "1a2b3c4", live: false, seen_at: Date.UTC(2026, 11, 18) / 1000 }).text,
    "1a2b3c4 (last seen Dec 18) · up to date");
});

test("the device's health from its hello, in words", async () => {
  const { healthText } = await import("../../src/homespeak/core/ui/devices.js");
  assert.equal(healthText(null), null);
  assert.equal(healthText({}), null);
  assert.equal(healthText({ at: 1 }), null);
  const good = healthText({ rssi: -58, bssid: "02:00:00:00:00:01", channel: 36, reset: "power_on", uptime_s: 11520,
    heap_free: 62464, heap_min: 49152, psram_free: 4404019, wifi_drops: 0, links: 1, at: 1 });
  assert.equal(good.cls, "");
  assert.equal(good.text, "Wi-Fi -58 dBm (good), access point 02:00:00:00:00:01, channel 36 · up 3 h 12 min · " +
    "last start: power on · memory 61 kB free (lowest 48 kB), PSRAM 4.2 MB");
  const bad = healthText({ rssi: -74, reset: "brownout", uptime_s: 40, wifi_drops: 2, links: 3 });
  assert.equal(bad.cls, "attn");
  assert.equal(bad.text, "Wi-Fi -74 dBm (weak) · up 40 s · last start: power dipped (brownout) · " +
    "Wi-Fi lost 2× since it started · reconnected to Homespeak 2×");
  const drop = healthText({ links: 2, drop: { why: "no pong", during: "turn,music", heap_free: 8192 } });
  assert.equal(drop.text, "reconnected to Homespeak 1× · last link ended during turn, music: no pong (memory 8 kB free)");
});

test("a firmware update in words", async () => {
  const { jobText } = await import("../../src/homespeak/core/ui/devices.js");
  assert.equal(jobText(null), "");
  assert.equal(jobText({ state: "waiting", version: "1a2b3c4", blocker: "a sleep sound is playing" }),
    "Waiting to update to 1a2b3c4: a sleep sound is playing");
  assert.equal(jobText({ state: "downloading", version: "1a2b3c4", pct: 40 }), "Downloading 1a2b3c4: 40%");
  assert.equal(jobText({ state: "rolled_back", version: "1a2b3c4", from: "9a567cc" }),
    "1a2b3c4 didn't confirm, so it went back to 9a567cc");
  assert.equal(jobText({ state: "confirmed", version: "1a2b3c4" }), "Updated to 1a2b3c4");
});

// A stand-in for the page's h(): nodes whose replaceChildren, like the DOM's, prints a non-node argument as text.
function fakeH() {
  const node = (tag, attrs = {}, kids = []) => ({
    nodeType: 1, tag, attrs, kids,
    isConnected: false,
    replaceChildren(...args) { this.kids = args.map((a) => (a && a.nodeType ? a : String(a))); },
    get text() { return this.kids.map((k) => (typeof k === "string" ? k : k.text)).join(""); },
  });
  return (tag, attrs, ...kids) => node(tag, attrs,
    kids.flat().filter((c) => c !== null && c !== undefined && c !== false).map((c) => (c.nodeType ? c : String(c))));
}

test("the Firmware box never prints null for a line that isn't there", async () => {
  const { firmwareBox } = await import("../../src/homespeak/core/ui/devices.js");
  const newest = { version: "firmware-21-1-1-gd8a7316+p2only", built_at: "2026-12-19T20:00:00Z" };
  const dev = {
    id: "homelab-display",
    firmware: { state: "update_available", running: "firmware-20", live: true, newest, behind_builds: 1, job: null },
    firmware_settings: { updates: true },
  };
  const box = firmwareBox({ h: fakeH(), api: async () => ({}), toast: () => {}, ask: async () => false, dev });
  assert.ok(box.kids.every((k) => typeof k !== "string"), `stray text in the box: ${JSON.stringify(box.kids.filter((k) => typeof k === "string"))}`);
  assert.doesNotMatch(box.text, /null|undefined|false/);
  assert.match(box.text, /Update to firmware-21-1-1-gd8a7316\+p2only/);
  const settings = box.kids.find((k) => k.attrs?.class === "fw-settings");
  assert.ok(settings);
  assert.equal(settings.kids.length, 1, "one toggle: Updates from Homespeak (the lock is gone, D107)");
  assert.doesNotMatch(box.text, /Locked/);
});

test("a link taken over by another address, in words (#24)", async () => {
  const { linkText } = await import("../../src/homespeak/core/ui/devices.js");
  assert.equal(linkText(undefined), null);
  assert.equal(linkText({}), null);
  const t = linkText({ takeovers: 3, last_from: "10.0.0.9", last_was: "10.0.0.5", held_back: 1 });
  assert.equal(t.cls, "attn");
  assert.match(t.text, /another address took its voice link 3×/);
  assert.match(t.text, /last from 10\.0\.0\.9, taking it from 10\.0\.0\.5/);
  assert.match(t.text, /1 reconnect held back/);
  assert.match(linkText({ held_back: 2 }).text, /^2 reconnects held back/);
  const st = deviceStatus(dev({ enabled: true, connected: true, links: { takeovers: 1 } }, {}));
  assert.deepEqual(st, { cls: "attn", text: "Needs attention: another connection is using its voice link" });
  assert.equal(deviceStatus(dev({ enabled: false, links: { takeovers: 1 } }, {})).text, "Nothing turned on");
});
