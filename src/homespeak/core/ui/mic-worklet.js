// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The microphone's samples, passed to the page in blocks of 2048 (about 43 ms at 48 kHz) for voice.js to turn into
// 16 kHz PCM and send. It outputs nothing.
class HomespeakMic extends AudioWorkletProcessor {
  constructor() { super(); this.buf = new Float32Array(2048); this.n = 0; }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch) {
      for (let i = 0; i < ch.length; i++) {
        this.buf[this.n++] = ch[i];
        if (this.n === this.buf.length) { this.port.postMessage(this.buf.slice(0)); this.n = 0; }
      }
    }
    return true;
  }
}
registerProcessor("homespeak-mic", HomespeakMic);
