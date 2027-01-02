// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Tap to talk on the Talk page. One tap starts listening; the words show as they are recognised; the turn ends on
// its own when you stop talking (the server's end of speech, the same rules and timeouts as a nightstand), or at a
// second tap; Cancel drops it. Then the answer streams in and, with "Speak replies" on, is spoken.
//
// The top half is plain logic with no browser in it (the state machine, resampling, the level meter), so
// tests/js/voice.test.mjs runs it under node. The bottom half (startVoice) is the browser glue: the microphone, the
// websocket to api/chat/stream and the audio output.

export const PHASES = ["idle", "starting", "listening", "thinking", "speaking", "error"];

export const initial = () => ({ phase: "idle", partial: "", level: 0, error: "" });

// What the page says, per phase: never "hold the button".
export function statusText(s) {
  switch (s.phase) {
    case "starting": return "Starting the microphone…";
    case "listening": return "Listening… it sends when you stop talking. Tap to send now.";
    case "thinking": return "Thinking…";
    case "speaking": return "Speaking… tap to stop.";
    case "error": return s.error;
    default: return "Tap the mic and talk.";
  }
}

export function buttonLabel(s) {
  return { idle: "Talk", error: "Talk", starting: "Starting the microphone", listening: "Send now",
           thinking: "Thinking", speaking: "Stop speaking" }[s.phase];
}

// getUserMedia's error names, in plain words. NotAllowedError is a "Don't Allow" (or a blocked site).
export function micErrorMessage(name) {
  switch (name) {
    case "NotAllowedError": case "SecurityError":
      return "The microphone is blocked for this page. On iPhone: tap aA in the address bar, Website Settings, " +
             "Microphone, Allow (or Settings, Apps, Safari, Microphone). Then tap the mic again.";
    case "NotFoundError": case "OverconstrainedError": return "No microphone was found.";
    case "NotReadableError": case "AbortError": return "The microphone is busy in another app. Close it and try again.";
    case "insecure": return "The microphone only works over https: open the page at its https address.";
    case "unsupported": return "This browser can't stream the microphone. Type instead.";
    default: return `The microphone didn't start (${name || "unknown error"}).`;
  }
}

export const DROPPED = "The connection dropped before the answer came. Check the connection and tap the mic to try again.";

// One step of the machine: the next state and what the glue should do ("start", "listen", "stop", "mic_off",
// "speak", "hush", "abort", "close"). Events: tap, cancel, mic_ready, mic_error {name}, level {value}, partial
// {text}, heard {text}, listened, done {text, speak}, failed {message}, dropped, spoken.
export function step(s, ev) {
  const to = (phase, extra = {}, effects = []) => ({ state: { ...s, phase, ...extra }, effects });
  const same = { state: s, effects: [] };
  switch (ev.type) {
    case "tap":
      if (s.phase === "idle" || s.phase === "error") return to("starting", { partial: "", level: 0, error: "" }, ["start"]);
      if (s.phase === "listening") return to("thinking", { level: 0 }, ["stop"]);
      if (s.phase === "speaking") return to("idle", {}, ["hush"]);
      return same;                                    // starting, thinking: Cancel is the way out
    case "cancel":
      if (s.phase === "idle") return same;
      if (s.phase === "error") return to("idle", { error: "" });
      return to("idle", { level: 0, partial: "" }, ["abort"]);
    case "mic_ready":
      return s.phase === "starting" ? to("listening", {}, ["listen"]) : same;
    case "mic_error":
      return s.phase === "starting" ? to("error", { error: micErrorMessage(ev.name), level: 0 }, ["abort"]) : same;
    case "level":
      return s.phase === "listening" ? { state: { ...s, level: ev.value }, effects: [] } : same;
    case "partial":
      return s.phase === "listening" || s.phase === "thinking" ? { state: { ...s, partial: ev.text || "" }, effects: [] } : same;
    case "heard":
      if (s.phase === "listening") return to("thinking", { partial: ev.text || "", level: 0 }, ["mic_off"]);
      return s.phase === "thinking" ? { state: { ...s, partial: ev.text || "" }, effects: [] } : same;
    case "listened":
      return s.phase === "listening" ? to("thinking", { level: 0 }, ["mic_off"]) : same;
    case "done":
      if (s.phase !== "thinking" && s.phase !== "listening") return same;
      if (ev.speak && ev.text) return to("speaking", { level: 0 }, ["mic_off", "close", "speak"]);
      return to("idle", { level: 0 }, ["mic_off", "close"]);
    case "failed":
      if (s.phase === "idle" || s.phase === "error") return same;
      return to("error", { error: ev.message || "Something went wrong.", level: 0 }, ["abort"]);
    case "dropped":
      if (s.phase === "starting" || s.phase === "listening" || s.phase === "thinking")
        return to("error", { error: DROPPED, level: 0 }, ["abort"]);
      return same;                                    // closing after the answer is the normal end
    case "spoken":
      return s.phase === "speaking" ? to("idle") : same;
    default:
      return same;
  }
}

// The mic's float samples (the device's rate, 44.1 or 48 kHz on a phone) as 16 kHz mono 16-bit PCM, what a
// nightstand sends, chunk by chunk with no seams between chunks. A low-pass filter first (63-tap windowed sinc,
// 7 kHz), so what is above 8 kHz doesn't fold back into the speech band, then linear interpolation at the output
// rate. Speaker recognition compares these with the voiceprint: a box filter (until Dec 18 2026) left a third of a
// 15 kHz tone in. Positions are kept as whole numbers (in 1/outRate steps), so chunking never changes a sample.
export class Downsampler {
  constructor(inRate, outRate = 16000) {
    this.inRate = Math.round(inRate); this.outRate = outRate;
    this.taps = lowpass(Math.min(7000, outRate * 0.4375) / this.inRate, 63);
    this.hist = new Float32Array(this.taps.length - 1);
    this.num = 0;               // the next output's position past the last chunk's start, times outRate
    this.last = 0;              // the previous chunk's last filtered sample (index -1)
  }
  push(input) {
    const n = input.length, L = this.taps.length, taps = this.taps;
    if (!n) return new Int16Array(0);
    const buf = new Float32Array(L - 1 + n);
    buf.set(this.hist); buf.set(input, L - 1);
    const y = new Float32Array(n);
    for (let i = 0; i < n; i++) {
      let acc = 0;
      for (let k = 0; k < L; k++) acc += taps[k] * buf[i + k];
      y[i] = acc;
    }
    this.hist = buf.slice(n);
    const at = (j) => (j < 0 ? this.last : y[j]);
    const out = new Int16Array(Math.ceil(n * this.outRate / this.inRate) + 2);
    let k = 0, num = this.num;
    while (num <= (n - 1) * this.outRate) {
      const j = Math.floor(num / this.outRate), r = num - j * this.outRate;
      const v = r ? (at(j) * (this.outRate - r) + at(j + 1) * r) / this.outRate : at(j);
      out[k++] = Math.max(-32768, Math.min(32767, Math.round(v * 32767)));
      num += this.inRate;
    }
    this.num = num - n * this.outRate;
    this.last = y[n - 1];
    return out.slice(0, k);
  }
}

// A windowed-sinc low-pass (Hamming), `fc` the cutoff as a fraction of the sample rate; unity gain at 0 Hz.
function lowpass(fc, n) {
  const m = (n - 1) / 2, h = new Float32Array(n);
  let sum = 0;
  for (let i = 0; i < n; i++) {
    const x = i - m;
    const sinc = x === 0 ? 2 * fc : Math.sin(2 * Math.PI * fc * x) / (Math.PI * x);
    h[i] = sinc * (0.54 - 0.46 * Math.cos((2 * Math.PI * i) / (n - 1)));
    sum += h[i];
  }
  for (let i = 0; i < n; i++) h[i] /= sum;
  return h;
}

// 0..1 for the level meter: -60 dBFS is silent, -12 dBFS (talking close to a phone) is full.
export function levelOf(samples) {
  if (!samples.length) return 0;
  let sum = 0;
  for (const v of samples) sum += v * v;
  const db = 10 * Math.log10(sum / samples.length + 1e-12);
  return Math.max(0, Math.min(1, (db + 60) / 48));
}

// The websocket's address, relative like every URL here (so it works under a path prefix and behind a proxy).
export function streamURL(href) {
  const u = new URL("api/chat/stream", href);
  u.protocol = u.protocol === "https:" ? "wss:" : "ws:";
  u.search = ""; u.hash = "";
  return u.href;
}

// ------------------------------------------------------------------ the browser glue
// The microphone as Talk and Settings > Voices enrollment both take it, so a voiceprint enrolled on this page hears
// the same processing as the page's turns.
export const MIC = { audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } };

// The mic's float samples, block by block, to `take`; returns the nodes to disconnect.
export async function micTap(ac, stream, take) {
  const src = ac.createMediaStreamSource(stream);
  const mute = ac.createGain(); mute.gain.value = 0; mute.connect(ac.destination);
  let tap;
  try {
    await ac.audioWorklet.addModule(new URL("./mic-worklet.js", import.meta.url).href);
    tap = new AudioWorkletNode(ac, "homespeak-mic");
    tap.port.onmessage = (e) => take(e.data);
  } catch {                                    // no AudioWorklet: the older processor node does the same
    tap = ac.createScriptProcessor(2048, 1, 1);
    tap.onaudioprocess = (e) => take(new Float32Array(e.inputBuffer.getChannelData(0)));
  }
  src.connect(tap); tap.connect(mute);
  return [src, tap, mute];
}

// Settings > Voices: one enrollment phrase, tap to start and tap to stop like Talk, and it stops by itself once
// the speaker has been quiet for QUIET_STOP_MS after speaking (or at MAX_PHRASE_MS). Resolves to 16 kHz mono
// 16-bit PCM (an ArrayBuffer), or null when cancelled. opts: { onLevel(0..1), signal: { stop(), cancel() } set here }
export const QUIET_STOP_MS = 1300, MAX_PHRASE_MS = 10000;
export async function recordPhrase(opts = {}) {
  const ac = unlockAudio();
  if (!globalThis.isSecureContext || !navigator.mediaDevices?.getUserMedia || !ac) throw new Error(micErrorMessage("unsupported"));
  let stream;
  try { stream = await navigator.mediaDevices.getUserMedia(MIC); }
  catch (x) { throw new Error(micErrorMessage(x?.name)); }
  if (ac.state !== "running") await ac.resume().catch(() => {});
  const down = new Downsampler(ac.sampleRate);
  const parts = [];
  let n = 0, spoke = false, quietSince = 0, done;
  const t0 = performance.now();
  const finished = new Promise((res) => { done = res; });
  const nodes = await micTap(ac, stream, (f32) => {
    const pcm = down.push(f32); parts.push(pcm); n += pcm.length;
    const level = levelOf(f32), now = performance.now();
    opts.onLevel?.(level);
    if (level > 0.35) { spoke = true; quietSince = 0; }
    else if (spoke && !quietSince) quietSince = now;
    if ((spoke && quietSince && now - quietSince > QUIET_STOP_MS) || now - t0 > MAX_PHRASE_MS) done(true);
  });
  if (opts.signal) { opts.signal.stop = () => done(true); opts.signal.cancel = () => done(false); }
  const keep = await finished;
  for (const x of nodes) { try { x.disconnect(); } catch { /* gone */ } if (x.port) x.port.onmessage = null; }
  stream.getTracks().forEach((t) => t.stop());
  if (!keep) return null;
  const out = new Int16Array(n); let at = 0;
  for (const p of parts) { out.set(p, at); at += p.length; }
  return out.buffer;
}

// One AudioContext for the page, made or resumed inside a tap: iOS Safari only lets audio play from a context a
// tap started, so the reply is spoken through it too (a new Audio() after a fetch stays silent there).
let ctx = null;
export function unlockAudio() {
  const AC = globalThis.AudioContext || globalThis.webkitAudioContext;
  if (!AC) return null;
  if (!ctx || ctx.state === "closed") ctx = new AC();
  if (ctx.state !== "running") ctx.resume().catch(() => {});
  return ctx;
}

let playingSrc = null;
// Play a WAV (the agent's voice from api/chat/speak) through the unlocked context. Resolves when it ends or stops.
export async function playWav(bytes) {
  const ac = unlockAudio();
  if (!ac) throw new Error("this browser can't play audio here");
  if (ac.state !== "running") await ac.resume().catch(() => {});
  const buf = await ac.decodeAudioData(bytes);
  hush();
  return new Promise((resolve) => {
    const src = ac.createBufferSource();
    src.buffer = buf; src.connect(ac.destination);
    src.onended = () => { if (playingSrc === src) playingSrc = null; resolve(); };
    playingSrc = src; src.start();
  });
}

// The slow-tool cue (#59): two soft notes, as the nightstands play on the realtime brain. Never over the reply: the
// page speaks the reply only once it is done.
export function earcon() {
  const ac = unlockAudio();
  if (!ac) return;
  let t = ac.currentTime;
  for (const [f, d] of [[660, 0.12], [880, 0.16]]) {
    const o = ac.createOscillator(), g = ac.createGain();
    o.frequency.value = f;
    g.gain.setValueAtTime(0, t);
    g.gain.linearRampToValueAtTime(0.09, t + 0.02);
    g.gain.linearRampToValueAtTime(0, t + d);
    o.connect(g); g.connect(ac.destination);
    o.start(t); o.stop(t + d);
    t += d;
  }
}

export function hush() {
  if (playingSrc) { const s = playingSrc; playingSrc = null; try { s.stop(); } catch { /* already stopped */ } }
}

// Runs one machine for the page. `on` gets every server event (to draw the chat) and every state change.
// opts: { agent(), conversation(), csrf(), speak(), fetchSpeech(text) -> ArrayBuffer, onEvent(ev), onState(s) }
export function startVoice(opts) {
  let s = initial();
  let ws = null, stream = null, nodes = [], pending = [], started = false, finished = false, lastText = "";
  const dispatch = (ev) => {
    const r = step(s, ev);
    s = r.state;
    opts.onState(s);
    for (const e of r.effects) run(e);
  };

  const sendAudio = (pcm) => {
    if (ws && ws.readyState === 1 && started) ws.send(pcm.buffer);
    else if (pending.length < 100) pending.push(pcm);         // the socket is still opening: keep ~10 s
  };
  const sendJSON = (o) => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); };
  const begin = () => {
    if (started || !ws || ws.readyState !== 1 || s.phase !== "listening") return;
    started = true;
    sendJSON({ t: "start", csrf: opts.csrf(), agent: opts.agent(), conversation: opts.conversation(),
      ...(opts.localSpeech && opts.localSpeech() ? { local_speech: true } : {}) });
    for (const p of pending) ws.send(p.buffer);
    pending = [];
  };

  function openSocket() {
    finished = false; started = false; pending = [];
    const sock = ws = new WebSocket(streamURL(location.href));
    sock.binaryType = "arraybuffer";
    sock.onopen = () => begin();
    sock.onmessage = (m) => {
      if (sock !== ws || typeof m.data !== "string") return;
      let ev; try { ev = JSON.parse(m.data); } catch { return; }
      opts.onEvent(ev);
      if (ev.t === "partial") dispatch({ type: "partial", text: ev.text });
      else if (ev.t === "heard") dispatch({ type: "heard", text: ev.text });
      else if (ev.t === "listened") dispatch({ type: "listened" });
      else if (ev.t === "delta") lastText += ev.text || "";
      else if (ev.t === "done") { finished = true; dispatch({ type: "done", text: ev.text || lastText, speak: opts.speak() }); }
      else if (ev.t === "error") { finished = true; dispatch({ type: "failed", message: ev.message }); }
    };
    sock.onclose = () => { if (sock === ws && !finished) dispatch({ type: "dropped" }); };
  }

  async function micOn() {
    const ac = unlockAudio();                    // first, still inside the tap
    if (!globalThis.isSecureContext) return dispatch({ type: "mic_error", name: "insecure" });
    if (!navigator.mediaDevices?.getUserMedia || !ac) return dispatch({ type: "mic_error", name: "unsupported" });
    lastText = "";
    openSocket();                                // meanwhile: the permission prompt can take a while
    try {
      stream = await navigator.mediaDevices.getUserMedia(MIC);
    } catch (x) { return dispatch({ type: "mic_error", name: x?.name }); }
    if (s.phase !== "starting") { micOff(); return; }   // cancelled while the prompt was up
    if (ac.state !== "running") await ac.resume().catch(() => {});
    const down = new Downsampler(ac.sampleRate);
    let chunk = [], n = 0, lastLevel = 0;
    const take = (f32) => {
      if (s.phase !== "listening") return;
      const now = performance.now();
      if (now - lastLevel > 60) { lastLevel = now; dispatch({ type: "level", value: levelOf(f32) }); }
      const pcm = down.push(f32);
      chunk.push(pcm); n += pcm.length;
      if (n >= 1600) {                           // 100 ms per message
        const out = new Int16Array(n); let at = 0;
        for (const c of chunk) { out.set(c, at); at += c.length; }
        chunk = []; n = 0; sendAudio(out);
      }
    };
    nodes = await micTap(ac, stream, take);
    if (s.phase !== "starting") { micOff(); return; }
    dispatch({ type: "mic_ready" });
  }

  function micOff() {
    for (const n of nodes) { try { n.disconnect(); } catch { /* gone */ } if (n.port) n.port.onmessage = null; }
    nodes = [];
    // the mic released, so iOS moves the output back to the loudspeaker for the reply
    if (stream) { stream.getTracks().forEach((t) => t.stop()); stream = null; }
  }

  function closeSocket(cancel) {
    const sock = ws; ws = null; started = false; pending = [];
    if (!sock) return;
    if (cancel && sock.readyState === 1) sock.send(JSON.stringify({ t: "cancel" }));
    try { sock.close(); } catch { /* closed */ }
  }

  async function speak() {
    try {
      const wav = await opts.fetchSpeech(lastText);
      if (s.phase === "speaking") await playWav(wav);
    } catch (x) { opts.onSpeechError?.(x); }
    dispatch({ type: "spoken" });
  }

  function run(effect) {
    if (effect === "start") micOn();
    else if (effect === "listen") begin();
    else if (effect === "stop") { micOff(); sendJSON({ t: "stop" }); }
    else if (effect === "mic_off") micOff();
    else if (effect === "close") closeSocket(false);
    else if (effect === "speak") speak();
    else if (effect === "hush") hush();
    else if (effect === "abort") { micOff(); hush(); closeSocket(!finished); }
  }

  return { tap: () => dispatch({ type: "tap" }), cancel: () => dispatch({ type: "cancel" }), get state() { return s; },
           dispatch };
}

// The line under a turn on Talk: who it was taken as, and what the voice check said (the server's "who" event,
// speakers/identity.py). Typed turns have no voice part.
export function whoText(ev) {
  if (!ev || ev.t !== "who") return "";
  const v = ev.voice;
  const voice = !v ? "" : v.reason === "too_short" ? "too short to tell" : v.reason === "match" ? `${v.name} (${v.score.toFixed(2)})`
    : `not sure (${v.name ? `closest ${v.name}, ` : ""}${v.score.toFixed(2)})`;
  if (ev.via === "conflict") return `Signed in as ${ev.signed_in}, but the voice sounds like ${v?.name} (${v?.score.toFixed(2)}): ` +
    `${ev.signed_in}'s personal things are off for this turn`;
  if (ev.via === "sign-in+voice") return `${ev.as} · signed in, and the voice matches (${v.score.toFixed(2)})`;
  if (ev.via === "sign-in") return `${ev.as} · signed in` + (voice ? `; voice: ${voice}` : "");
  if (ev.via === "voice") return `${ev.as} · by voice (${v.score.toFixed(2)})`;
  return voice ? `Voice: ${voice}` : "";
}
