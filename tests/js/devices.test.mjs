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

test("what it does and who answers, in plain words", () => {
  assert.equal(whatItDoes(dev({ enabled: true }, { enabled: true })), "Voice and screen");
  assert.equal(whatItDoes(dev({ enabled: true }, {})), "Voice");
  assert.equal(whatItDoes(dev({}, { enabled: true })), "Screen");
  assert.equal(agentLabel("rocky"), "Rocky");
  assert.equal(agentLabel(""), "");
});
