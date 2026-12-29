// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// Everything the Satellite1 plays for Homespeak, mixed to one 16 kHz mono stream: reply speech, cues (the wake
// chime, the spoken pairing code), the timer and alarm ring, and a looping sleep sound with fades, ducking and the
// sleep timer. A port of the Mac app's Mixer (clients/macos/Sources/NightstandCore/Mixer.swift) and the laptop's
// mixer.py; the board's own mixer then adds FutureProofHomes' announcements and music. Thread-safe: the audio task
// renders while the main loop changes things. Portable.
#include <cstddef>
#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <vector>

#include "sounds.h"

namespace hs_core {

struct MixerConst {
  static constexpr double kFadeInS = 2.0;
  static constexpr double kFadeOutS = 3.0;
  static constexpr double kSleepFadeS = 30.0;  // the sleep timer fades out over the last 30 s
  static constexpr double kDuckS = 0.15;
  // The sleep sound is hushed (silent) while someone may be talking: from a wake until the turn ends (item 264).
  // Down fast, so the words after the wake word are heard without it; back gently once the turn is over.
  static constexpr double kHushS = 0.15;
  static constexpr double kUnhushS = 1.0;
  static constexpr double kRingMaxS = 300.0;   // as the server: a timer nobody stops rings for 5 minutes
  static constexpr double kAlarmRingMaxS = 600.0;
  static constexpr double kRingPeriodS = 4.0;  // a burst of notes, then quiet, every 4 s
  static constexpr double kRingBurstS = 1.2;
  static constexpr int kMaxVolume = 8;
};

// A gain that moves linearly towards a target, full scale per `seconds`.
struct Ramp {
  float value = 0.0f;
  float target = 0.0f;
  double seconds = 0.1;
  explicit Ramp(float v = 0.0f) : value(v), target(v) {}
  void go(float t, double s) {
    this->target = t;
    this->seconds = s > 1e-3 ? s : 1e-3;
  }
  float step(uint32_t rate) {
    if (this->value != this->target) {
      const float st = static_cast<float>(1.0 / (this->seconds * rate));
      this->value = this->value < this->target ? std::min(this->target, this->value + st)
                                               : std::max(this->target, this->value - st);
    }
    return this->value;
  }
};

class Mixer {
 public:
  explicit Mixer(uint32_t rate = 16000, size_t speech_capacity_s = 4);

  // ---- reply speech (speaker frames): dropped by stop_playback
  void add_speech(const uint8_t *le_pcm, size_t samples);
  void clear_speech();
  double speech_pending_s();
  // How much reply speech it can hold, in seconds (0 if the buffer couldn't be allocated).
  double speech_capacity_s() const { return static_cast<double>(this->speech_cap_) / this->rate_; }

  // ---- cues: played once, in order, after a gap; not cleared by stop_playback
  void add_cue(Pcm pcm, float gain, size_t gap_samples = 0);
  void clear_cues();
  bool cue_playing();

  // ---- sleep sound
  // Play (or switch to) `id`. For the sound already playing it doesn't restart: it only sets the sleep timer to
  // `minutes` from now, or clears it when minutes is absent.
  void play(const std::string &id, std::shared_ptr<LoopSource> loop, std::optional<int> volume,
            std::optional<double> minutes, double now);
  void stop();
  void set_volume(int level);
  std::string sound_id();
  int volume();
  std::optional<double> ends_at();  // local clock
  bool playing();

  // ---- ducking: the sleep sound is lowered by duck_db during a turn and while a timer rings
  void set_duck(bool on, double now);
  void set_duck_db(float db);
  // ---- hush: the sleep sound goes silent (it keeps its place in the loop) while on, and comes back when off,
  // unless it was stopped meanwhile. Ducking alone (duck_db) left a broadband sound like the ocean loud enough in
  // the mic for its noise suppression to take the "s" of "stop" with it (Dec 27-28 2026, "Top for sound").
  void set_hush(bool on);
  bool hushed();

  // ---- the ring
  void ring(double seconds, bool alarm, double now);
  void stop_ring();
  void hold_ring(bool held);  // quiet while someone talks or a reply plays, keeping its rhythm
  bool ring_held();
  bool ringing(double now);
  bool alarm_sound();

  // Anything to render: speech, cues, a ring, a sleep sound (or its fade).
  bool active(double now);
  // Fills out with n samples (overwrites). `now` is the local clock in seconds.
  void render(int16_t *out, size_t n, double now);

 protected:
  float duck_target_(double now) const;
  float ring_sample_(uint64_t t) const;

  std::mutex lock_;
  uint32_t rate_;
  float duck_db_ = 18.0f;
  // speech: a ring buffer of samples
  std::shared_ptr<int16_t> speech_;
  size_t speech_cap_ = 0, speech_head_ = 0, speech_len_ = 0;
  // cues
  struct Cue {
    Pcm pcm;
    float gain;
    size_t gap;  // samples of silence before it
    size_t pos = 0;
  };
  std::deque<Cue> cues_;
  // sleep sound
  std::shared_ptr<LoopSource> loop_;
  std::string sound_id_;
  int volume_ = 6;  // -8 dB: a loop plays about as loud as a reply (#144); the server's DEFAULT_VOLUME
  std::optional<double> ends_at_;
  Ramp fade_{0.0f};
  Ramp duck_{1.0f};
  bool duck_on_ = false;
  Ramp hush_{1.0f};
  std::vector<float> scratch_;
  // ring
  double ring_until_ = 0.0;
  uint64_t ring_phase_ = 0;
  bool ring_held_ = false;
  bool alarm_ = false;
};

}  // namespace hs_core
