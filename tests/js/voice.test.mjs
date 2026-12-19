// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The Talk page's tap to talk (src/homespeak/core/ui/voice.js): the state machine, the hints it shows, the
// resampler and the level meter. Run: node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DROPPED, Downsampler, buttonLabel, initial, levelOf, micErrorMessage, statusText, step, streamURL,
} from "../../src/homespeak/core/ui/voice.js";

// Feed events in order; the phases passed through and every effect asked for.
function play(events, s = initial()) {
  const phases = [], effects = [];
  for (const ev of events) {
    const r = step(s, ev);
    s = r.state; phases.push(s.phase); effects.push(...r.effects);
  }
  return { s, phases, effects };
}

test("one tap listens, the words show live, and it ends on its own when the speaker stops", () => {
  const { s, phases, effects } = play([
    { type: "tap" }, { type: "mic_ready" },
    { type: "level", value: 0.6 }, { type: "partial", text: "turn off" }, { type: "partial", text: "turn off the lamp" },
    { type: "listened" },                                    // the server's end of speech: no second tap
    { type: "heard", text: "turn off the lamp" },
    { type: "done", text: "Lamp's off.", speak: true }, { type: "spoken" },
  ]);
  assert.deepEqual(phases, ["starting", "listening", "listening", "listening", "listening", "thinking", "thinking",
                            "speaking", "idle"]);
  assert.deepEqual(effects, ["start", "listen", "mic_off", "mic_off", "close", "speak"]);
  assert.equal(s.partial, "turn off the lamp");
});

test("the live words and the level meter are in the state while listening", () => {
  let { s } = play([{ type: "tap" }, { type: "mic_ready" }, { type: "level", value: 0.4 }, { type: "partial", text: "what" }]);
  assert.equal(s.level, 0.4);
  assert.equal(s.partial, "what");
  s = step(s, { type: "partial", text: "what time" }).state;
  assert.equal(s.partial, "what time");
  s = step(s, { type: "heard", text: "what time is it" }).state;
  assert.equal(s.phase, "thinking");
  assert.equal(s.level, 0);                                  // the meter drops once it stops listening
  assert.equal(step(s, { type: "level", value: 0.9 }).state.level, 0);
});

test("a second tap while listening sends now", () => {
  const { s, effects } = play([{ type: "tap" }, { type: "mic_ready" }, { type: "tap" }]);
  assert.equal(s.phase, "thinking");
  assert.deepEqual(effects, ["start", "listen", "stop"]);
});

test("taps while starting or thinking do nothing (Cancel is the way out); a tap while speaking stops it", () => {
  assert.equal(play([{ type: "tap" }, { type: "tap" }]).s.phase, "starting");
  const thinking = play([{ type: "tap" }, { type: "mic_ready" }, { type: "listened" }, { type: "tap" }]);
  assert.equal(thinking.s.phase, "thinking");
  const speaking = play([{ type: "tap" }, { type: "mic_ready" }, { type: "listened" },
                         { type: "done", text: "Hi.", speak: true }, { type: "tap" }]);
  assert.equal(speaking.s.phase, "idle");
  assert.equal(speaking.effects.at(-1), "hush");
});

test("cancel drops the turn from any phase", () => {
  for (const pre of [[{ type: "tap" }], [{ type: "tap" }, { type: "mic_ready" }],
                     [{ type: "tap" }, { type: "mic_ready" }, { type: "listened" }],
                     [{ type: "tap" }, { type: "mic_ready" }, { type: "listened" }, { type: "done", text: "Hi.", speak: true }]]) {
    const { s, effects } = play([...pre, { type: "cancel" }]);
    assert.equal(s.phase, "idle");
    assert.equal(effects.at(-1), "abort");
  }
  assert.deepEqual(play([{ type: "cancel" }]).effects, []);
});

test("without Speak replies the answer ends the turn", () => {
  const { s, effects } = play([{ type: "tap" }, { type: "mic_ready" }, { type: "listened" },
                               { type: "done", text: "Okay.", speak: false }]);
  assert.equal(s.phase, "idle");
  assert.ok(!effects.includes("speak"));
  // nothing heard, nothing said: nothing to speak either
  assert.equal(play([{ type: "tap" }, { type: "mic_ready" }, { type: "heard", text: "" },
                     { type: "done", text: "", speak: true }]).s.phase, "idle");
});

test("a blocked microphone says so in plain words, and a tap tries again", () => {
  const { s, effects } = play([{ type: "tap" }, { type: "mic_error", name: "NotAllowedError" }]);
  assert.equal(s.phase, "error");
  assert.match(statusText(s), /microphone is blocked/);
  assert.match(statusText(s), /Website Settings/);
  assert.deepEqual(effects, ["start", "abort"]);
  assert.equal(step(s, { type: "tap" }).state.phase, "starting");
  assert.equal(step(s, { type: "cancel" }).state.phase, "idle");     // Dismiss
  assert.match(micErrorMessage("insecure"), /https/);
  assert.match(micErrorMessage("NotFoundError"), /No microphone/);
});

test("a dropped connection is an error until the answer is in; after it, closing is normal", () => {
  for (const pre of [[{ type: "tap" }], [{ type: "tap" }, { type: "mic_ready" }],
                     [{ type: "tap" }, { type: "mic_ready" }, { type: "listened" }]]) {
    const { s } = play([...pre, { type: "dropped" }]);
    assert.equal(s.phase, "error");
    assert.equal(statusText(s), DROPPED);
  }
  const after = play([{ type: "tap" }, { type: "mic_ready" }, { type: "listened" },
                      { type: "done", text: "Hi.", speak: true }, { type: "dropped" }]);
  assert.equal(after.s.phase, "speaking");
  const failed = play([{ type: "tap" }, { type: "mic_ready" }, { type: "failed", message: "no agent 'x'" }]);
  assert.equal(failed.s.phase, "error");
  assert.equal(statusText(failed.s), "no agent 'x'");
});

test("the page never tells you to hold the button", () => {
  const states = ["idle", "starting", "listening", "thinking", "speaking"].map((phase) => ({ ...initial(), phase }));
  for (const s of states) {
    assert.doesNotMatch(statusText(s), /hold/i);
    assert.ok(buttonLabel(s));
  }
  assert.match(statusText(initial()), /^Tap the mic/);
  assert.match(statusText({ ...initial(), phase: "listening" }), /when you stop talking.*Tap to send now/);
});

test("48 kHz and 44.1 kHz become 16 kHz, with no seams between chunks", () => {
  for (const rate of [48000, 44100]) {
    const d = new Downsampler(rate);
    const tone = new Float32Array(rate).map((_, i) => 0.5 * Math.sin(2 * Math.PI * 440 * i / rate));
    let n = 0;
    const out = [];
    for (let i = 0; i < tone.length; i += 128) { const c = d.push(tone.subarray(i, i + 128)); n += c.length; out.push(...c); }
    assert.ok(Math.abs(n - 16000) <= 1, `${rate}: ${n}`);
    const peak = Math.max(...out.map(Math.abs));
    assert.ok(peak > 15000 && peak < 16500, `${rate}: peak ${peak}`);
    // the same samples in one chunk give the same output
    assert.deepEqual(Array.from(new Downsampler(rate).push(tone)), out);
  }
  // a tone above 8 kHz (it would fold back into speech) is filtered out, at both rates; speech-band tones pass
  for (const rate of [48000, 44100]) {
    for (const f of [9000, 12000, 15000]) {
      const hi = new Float32Array(rate).map((_, i) => 0.5 * Math.sin(2 * Math.PI * f * i / rate));
      const outHi = Array.from(new Downsampler(rate).push(hi), Math.abs).slice(100);
      assert.ok(Math.max(...outHi) < 400, `${rate} ${f} Hz: ${Math.max(...outHi)}`);
    }
    const mid = new Float32Array(rate).map((_, i) => 0.5 * Math.sin(2 * Math.PI * 3000 * i / rate));
    const outMid = Array.from(new Downsampler(rate).push(mid), Math.abs).slice(100);
    assert.ok(Math.max(...outMid) > 15500, `${rate} 3 kHz: ${Math.max(...outMid)}`);
  }
});

test("the level meter: silence is 0, talking close is near full", () => {
  assert.equal(levelOf(new Float32Array(512)), 0);
  assert.equal(levelOf(new Float32Array(0)), 0);
  const loud = new Float32Array(512).map((_, i) => 0.3 * Math.sin(i / 3));
  assert.ok(levelOf(loud) > 0.8);
  const soft = new Float32Array(512).map((_, i) => 0.01 * Math.sin(i / 3));
  assert.ok(levelOf(soft) > 0.1 && levelOf(soft) < levelOf(loud));
});

test("the websocket address follows the page: wss behind https (the proxy), under a path prefix too", () => {
  assert.equal(streamURL("https://homespeak.example.com/"), "wss://homespeak.example.com/api/chat/stream");
  assert.equal(streamURL("https://homespeak.example.lan/?x=1#talk"), "wss://homespeak.example.lan/api/chat/stream");
  assert.equal(streamURL("http://192.0.2.5:8780/hs/"), "ws://192.0.2.5:8780/hs/api/chat/stream");
});

test("the who line: sign-in first, the voice beside it, and a clash said plainly", async () => {
  const { whoText } = await import("../../src/homespeak/core/ui/voice.js");
  const ev = (via, voice, extra = {}) => ({ t: "who", as: via === "conflict" ? null : "Jordan", via, signed_in: "Jordan", voice, ...extra });
  assert.equal(whoText(ev("sign-in", null)), "Jordan · signed in");
  assert.equal(whoText(ev("sign-in", { reason: "too_short", score: 0 })), "Jordan · signed in; voice: too short to tell");
  assert.equal(whoText(ev("sign-in", { reason: "low_score", score: 0.519, name: "Jordan" })),
               "Jordan · signed in; voice: not sure (closest Jordan, 0.52)");
  assert.equal(whoText(ev("sign-in+voice", { reason: "match", score: 0.62, name: "Jordan" })),
               "Jordan · signed in, and the voice matches (0.62)");
  assert.match(whoText(ev("conflict", { reason: "match", score: 0.71, name: "Sam" })), /sounds like Sam .*Jordan's personal things are off/);
  assert.equal(whoText({ t: "who", as: "Sam", via: "voice", signed_in: null, voice: { reason: "match", score: 0.7, name: "Sam" } }),
               "Sam · by voice (0.70)");
  assert.equal(whoText({ t: "who", as: null, via: "", signed_in: null, voice: { reason: "low_score", score: 0.3 } }),
               "Voice: not sure (0.30)");
  assert.equal(whoText({ t: "partial" }), "");
});
