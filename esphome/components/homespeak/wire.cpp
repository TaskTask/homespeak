// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "wire.h"

namespace hs_core {

void pack_mic_frame(uint8_t turn, uint16_t seq, const int16_t *pcm, uint8_t *out) {
  out[0] = kKindMic;
  out[1] = turn;
  out[2] = static_cast<uint8_t>(seq & 0xFF);
  out[3] = static_cast<uint8_t>(seq >> 8);
  for (size_t i = 0; i < kFrameSamples; i++) {
    const uint16_t v = static_cast<uint16_t>(pcm[i]);
    out[kHeaderBytes + 2 * i] = static_cast<uint8_t>(v & 0xFF);
    out[kHeaderBytes + 2 * i + 1] = static_cast<uint8_t>(v >> 8);
  }
}

bool parse_frame(const uint8_t *data, size_t len, AudioFrame &out) {
  if (data == nullptr || len < kHeaderBytes || ((len - kHeaderBytes) & 1) != 0)
    return false;
  if (data[0] != kKindMic && data[0] != kKindSpeaker)
    return false;
  out.kind = data[0];
  out.turn = data[1];
  out.seq = static_cast<uint16_t>(data[2] | (data[3] << 8));
  out.pcm = data + kHeaderBytes;
  out.samples = (len - kHeaderBytes) / 2;
  return true;
}

void MicFramer::push(const int16_t *pcm, size_t n, const Sink &sink) {
  while (n > 0) {
    const size_t k = (kFrameSamples - this->fill_) < n ? (kFrameSamples - this->fill_) : n;
    for (size_t i = 0; i < k; i++)
      this->buf_[this->fill_ + i] = pcm[i];
    this->fill_ += k;
    pcm += k;
    n -= k;
    if (this->fill_ == kFrameSamples) {
      sink(this->buf_);
      this->fill_ = 0;
    }
  }
}

}  // namespace hs_core
