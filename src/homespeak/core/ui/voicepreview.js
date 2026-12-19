// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The agent editor's voice preview (D66): what the page sends to api/chat/voice-preview and what it says while
// it waits. Plain functions, no DOM, so node can test them (tests/js/voicepreview.test.mjs).

// The settings a preview may carry besides vendor, voice and model (the server checks them again).
export const PREVIEW_EXTRA = { elevenlabs: ["speed"], fish: ["latency", "temperature", "top_p", "level", "max_gain"] };
export const PREVIEW_MAX_TEXT = 300;

// The voice the form shows now, saved or not: {} for "Server default" (the agent's brain speaks with its own).
// `extra` is the saved block's other settings (speed, ...), kept only while the provider is still the saved one.
export function previewTts({ vendor, voice, model, extra = {}, savedVendor = "" }) {
  if (!vendor) return {};
  const out = {};
  if (vendor === savedVendor) {
    for (const k of PREVIEW_EXTRA[vendor] || []) if (extra[k] !== undefined && extra[k] !== null && extra[k] !== "") out[k] = extra[k];
  }
  out.vendor = vendor;
  out.voice = (voice || "").trim();
  if ((model || "").trim()) out.model = model.trim();
  return out;
}

// The default sample: a greeting from the agent by name to whoever is signed in.
export function sampleText(agentName, who) {
  const name = String(agentName || "").trim();
  const pretty = name && name !== "default" ? name.charAt(0).toUpperCase() + name.slice(1) : "your assistant";
  const person = String(who || "").trim() || "friend";
  return `Hi ${person}, it's ${pretty}. This is how I'll sound when you talk to me.`;
}

// What the preview can say before asking the server (the server checks it all again).
export function previewProblem(tts, text) {
  if (tts.vendor && !tts.voice) return "Choose a voice, or paste a voice ID, first.";
  const t = String(text || "").trim();
  if (!t) return "Type something for the voice to say.";
  if (t.length > PREVIEW_MAX_TEXT) return `A preview is at most ${PREVIEW_MAX_TEXT} characters.`;
  return "";
}

// The button's label for each step: idle, loading (the provider is speaking it), playing.
export function previewLabel(phase) {
  return phase === "loading" ? "Loading…" : phase === "playing" ? "■ Stop" : "▶ Preview";
}

// A failed preview in plain words, from the HTTP status and the server's own error.
export function previewError(status, error) {
  const why = String(error || "").trim();
  if (status === 429) return why || "That's a lot of previews; wait a minute.";
  if (status === 503) return "The voice engine isn't answering; try again in a moment.";
  if (status === 502) return `The speech provider couldn't say it${why ? `: ${why}` : "."}`;
  return why || `The preview failed (${status}).`;
}
