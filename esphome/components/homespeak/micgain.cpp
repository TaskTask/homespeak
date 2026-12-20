// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "micgain.h"

#include <algorithm>
#include <cmath>

namespace hs_core {

MicGain::MicGain(float gain, float ceiling_dbfs, float release_s, int rate) {
  this->ceiling_ = std::floor(32767.0f * std::pow(10.0f, std::min(ceiling_dbfs, 0.0f) / 20.0f));
  this->release_ = 1.0f - std::exp(-1.0f / (std::max(release_s, 1e-3f) * static_cast<float>(rate)));
  this->set_gain(gain);
  this->cur_ = this->gain_;
}

void MicGain::set_gain(float gain) {
  this->gain_ = std::clamp(gain, 1.0f, 16.0f);
  this->cur_ = std::min(this->cur_, this->gain_);
}

void MicGain::process(int16_t *pcm, size_t n) {
  if (this->gain_ == 1.0f) {
    return;  // no boost: the samples are already within full scale
  }
  for (size_t i = 0; i < n; i++) {
    const float x = static_cast<float>(pcm[i]);
    // recover towards the boost, then take it down at once if this sample would pass the ceiling
    this->cur_ += (this->gain_ - this->cur_) * this->release_;
    const float a = std::fabs(x);
    if (a * this->cur_ > this->ceiling_)
      this->cur_ = this->ceiling_ / a;
    const float y = std::clamp(x * this->cur_, -this->ceiling_, this->ceiling_);
    pcm[i] = static_cast<int16_t>(std::lrint(y));
  }
}

}  // namespace hs_core
