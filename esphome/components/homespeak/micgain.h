// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// The mic gain for turns: a fixed boost with a peak limiter in front of the ceiling, so quiet speech reaches
// speech to text loud enough and loud speech never clips. ESPHome's own gain_factor clamps (hard clipping), which a
// loud turn at -8 dBFS would hit at x4 (+12 dB). Portable: the host tests (esphome/tests) build it too.
//
// The limiter has no look-ahead: a sample that would pass the ceiling takes the gain down at once (attack 0), and
// the gain comes back towards the boost with a time constant (release), so a loud word is turned down as a whole
// rather than having its peaks cut off. |out| never passes the ceiling.
#include <cstddef>
#include <cstdint>

namespace hs_core {

class MicGain {
 public:
  // gain: the boost (linear, 1 = none). ceiling_dbfs: the limiter's ceiling. release_s: how fast the gain recovers.
  explicit MicGain(float gain = 1.0f, float ceiling_dbfs = -1.0f, float release_s = 0.15f, int rate = 16000);
  void set_gain(float gain);
  float gain() const { return this->gain_; }
  // In place. Keeps its state between calls (one turn's audio is one stream); reset() at the start of a turn.
  void process(int16_t *pcm, size_t n);
  void reset() { this->cur_ = this->gain_; }
  // The gain in use now (below gain() while the limiter holds a loud word down).
  float current() const { return this->cur_; }

 protected:
  float gain_ = 1.0f;
  float ceiling_;  // in sample units
  float release_;  // per sample, the share of the way back to gain_
  float cur_ = 1.0f;
};

}  // namespace hs_core
