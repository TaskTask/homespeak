// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// Homespeak's audio frames (docs/protocol.md, "Audio frames"): a 4-byte header, then 16 kHz mono s16le PCM.
// Portable: no ESP-IDF, so the host tests (esphome/tests) build it too.
#include <cstddef>
#include <cstdint>
#include <functional>

namespace hs_core {

constexpr int kSampleRate = 16000;
constexpr size_t kFrameSamples = 320;  // 20 ms: the server closes the link (4003) on any other mic frame size
constexpr size_t kFramePcmBytes = kFrameSamples * 2;
constexpr size_t kHeaderBytes = 4;
constexpr size_t kMicFrameBytes = kHeaderBytes + kFramePcmBytes;
constexpr uint8_t kKindMic = 0x01;
constexpr uint8_t kKindSpeaker = 0x02;

// Writes a mic frame (header and 320 samples, little-endian) into out, which holds kMicFrameBytes.
void pack_mic_frame(uint8_t turn, uint16_t seq, const int16_t *pcm, uint8_t *out);

struct AudioFrame {
  uint8_t kind = 0;
  uint8_t turn = 0;
  uint16_t seq = 0;
  const uint8_t *pcm = nullptr;  // little-endian s16, into the caller's buffer
  size_t samples = 0;
};

// False for a frame shorter than the header, an odd PCM length or an unknown kind (dropped silently, as the server).
bool parse_frame(const uint8_t *data, size_t len, AudioFrame &out);

// Cuts mic audio of any length into exact 20 ms frames.
class MicFramer {
 public:
  using Sink = std::function<void(const int16_t *frame)>;
  void push(const int16_t *pcm, size_t n, const Sink &sink);
  void reset() { this->fill_ = 0; }

 protected:
  int16_t buf_[kFrameSamples]{};
  size_t fill_ = 0;
};

}  // namespace hs_core
