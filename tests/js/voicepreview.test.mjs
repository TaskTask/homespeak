// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The agent editor's voice preview (src/homespeak/core/ui/voicepreview.js): what the page sends and says.
// Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ELEVEN_KEYS, PREVIEW_MAX_TEXT, aboutForVoice, elevenSettings, previewError, previewLabel, previewProblem, previewTts,
  sampleText, takesTags,
} from "../../src/homespeak/core/ui/voicepreview.js";

test("the preview speaks the voice the form shows now, saved or not", () => {
  assert.deepEqual(previewTts({ vendor: "", voice: "x" }), {});           // Server default: the brain's own voice
  assert.deepEqual(previewTts({ vendor: "elevenlabs", voice: " abc ", model: "" }), { vendor: "elevenlabs", voice: "abc" });
  assert.deepEqual(previewTts({ vendor: "fish", voice: "ref", model: "s2.1-pro-free" }),
    { vendor: "fish", voice: "ref", model: "s2.1-pro-free" });
});

test("saved settings (speed, ...) go with it only while the provider is still the saved one", () => {
  const extra = { speed: 1.1, temperature: 0.3, fallback: { vendor: "x" } };
  assert.deepEqual(previewTts({ vendor: "elevenlabs", voice: "abc", extra, savedVendor: "elevenlabs" }),
    { speed: 1.1, vendor: "elevenlabs", voice: "abc" });
  assert.deepEqual(previewTts({ vendor: "fish", voice: "r", extra, savedVendor: "elevenlabs" }), { vendor: "fish", voice: "r" });
  assert.deepEqual(previewTts({ vendor: "fish", voice: "r", extra, savedVendor: "fish" }),
    { temperature: 0.3, vendor: "fish", voice: "r" });
});

test("the default sample greets the signed-in person by name, from the agent", () => {
  assert.equal(sampleText("rocky", "Jordan"), "Hi Jordan, it's Rocky. This is how I'll sound when you talk to me.");
  assert.equal(sampleText("default", ""), "Hi friend, it's your assistant. This is how I'll sound when you talk to me.");
  assert.ok(sampleText("x".repeat(40), "y".repeat(40)).length < PREVIEW_MAX_TEXT);
});

test("what is wrong is said before asking the server", () => {
  assert.match(previewProblem({ vendor: "fish", voice: "" }, "Hi"), /voice/);
  assert.match(previewProblem({}, "   "), /Type something/);
  assert.match(previewProblem({}, "x".repeat(PREVIEW_MAX_TEXT + 1)), /at most/);
  assert.equal(previewProblem({}, "Hi"), "");
  assert.equal(previewProblem({ vendor: "elevenlabs", voice: "abc" }, "Hi"), "");
});

test("button labels and plain errors", () => {
  assert.equal(previewLabel("idle"), "▶ Preview");
  assert.equal(previewLabel("loading"), "Loading…");
  assert.equal(previewLabel("playing"), "■ Stop");
  assert.equal(previewError(502, "tts 401: invalid_api_key"), "The speech provider couldn't say it: tts 401: invalid_api_key");
  assert.match(previewError(429, "That's a lot of previews; try again in 20 s."), /20 s/);
  assert.match(previewError(503, "voice engine not reachable"), /isn't answering/);
  assert.equal(previewError(422, "choose a voice first"), "choose a voice first");
  assert.equal(previewError(500, ""), "The preview failed (500).");
});

test("the ElevenLabs delivery fields become voice-block keys (D95, D96)", () => {
  assert.deepEqual(elevenSettings({ about: "  warm,\n calm ", stability: "0.4", similarity: "", style: "0", tags: true, model: "eleven_v4_turbo" }),
    { about: "warm, calm", stability: 0.4, style: 0, tags: true });
  assert.deepEqual(elevenSettings({ tags: true, model: "eleven_flash_v2_5" }), {});      // Flash would read tags aloud
  assert.ok(takesTags("eleven_v3") && takesTags("eleven_v4") && !takesTags("") && !takesTags("eleven_turbo_v2_5"));
  assert.deepEqual(ELEVEN_KEYS.sort(), ["about", "similarity_boost", "stability", "style", "tags"]);
});

test("picking a voice fills in its description unless the person wrote their own", () => {
  assert.equal(aboutForVoice("", "", "Warm and calm"), "Warm and calm");
  assert.equal(aboutForVoice("Old voice text", "Old voice text", "New voice"), "New voice");
  assert.equal(aboutForVoice("My own words", "Old voice text", "New voice"), "My own words");
});
