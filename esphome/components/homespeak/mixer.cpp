// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "mixer.h"

#include <algorithm>
#include <cmath>

namespace hs_core {

namespace {
struct Note {
  float hz;
  float start;
};
// The timer and alarm rings: three two-tone notes, or a rising arpeggio, as the Mac app and the laptop.
const Note kTimerNotes[] = {{1319, 0.0f}, {988, 0.4f}, {1319, 0.8f}};
const Note kAlarmNotes[] = {{784, 0.0f},  {988, 0.15f}, {1175, 0.3f}, {1568, 0.45f},
                            {784, 0.7f},  {988, 0.85f}, {1175, 0.95f}, {1568, 1.05f}};
constexpr float kTimerNoteS = 0.3f, kTimerGain = 0.35f;
constexpr float kAlarmNoteS = 0.14f, kAlarmGain = 0.45f;
}  // namespace

Mixer::Mixer(uint32_t rate, size_t speech_capacity_s) : rate_(rate) {
  this->speech_cap_ = rate * speech_capacity_s;
  this->speech_ = big_array<int16_t>(this->speech_cap_);
  if (!this->speech_)
    this->speech_cap_ = 0;
}

// ---------------------------------------------------------------------------------------------------------- speech
void Mixer::add_speech(const uint8_t *le_pcm, size_t samples) {
  std::lock_guard<std::mutex> g(this->lock_);
  int16_t *buf = this->speech_.get();
  for (size_t i = 0; i < samples && this->speech_len_ < this->speech_cap_; i++) {
    const size_t at = (this->speech_head_ + this->speech_len_) % this->speech_cap_;
    buf[at] = static_cast<int16_t>(le_pcm[2 * i] | (le_pcm[2 * i + 1] << 8));
    this->speech_len_++;
  }
}

void Mixer::clear_speech() {
  std::lock_guard<std::mutex> g(this->lock_);
  this->speech_head_ = 0;
  this->speech_len_ = 0;
}

double Mixer::speech_pending_s() {
  std::lock_guard<std::mutex> g(this->lock_);
  return static_cast<double>(this->speech_len_) / this->rate_;
}

// ------------------------------------------------------------------------------------------------------------ cues
void Mixer::add_cue(Pcm pcm, float gain, size_t gap_samples) {
  std::lock_guard<std::mutex> g(this->lock_);
  if (this->cues_.size() >= 32)
    return;
  this->cues_.push_back(Cue{std::move(pcm), gain, gap_samples, 0});
}

void Mixer::clear_cues() {
  std::lock_guard<std::mutex> g(this->lock_);
  this->cues_.clear();
}

bool Mixer::cue_playing() {
  std::lock_guard<std::mutex> g(this->lock_);
  return !this->cues_.empty();
}

// ----------------------------------------------------------------------------------------------------- sleep sound
void Mixer::play(const std::string &id, std::shared_ptr<LoopSource> loop, std::optional<int> volume,
                 std::optional<double> minutes, double now) {
  std::lock_guard<std::mutex> g(this->lock_);
  if (this->sound_id_ != id || !this->loop_ || this->fade_.target == 0.0f) {
    this->loop_ = std::move(loop);
    this->fade_ = Ramp(0.0f);
  }
  this->sound_id_ = id;
  if (volume)
    this->volume_ = std::max(0, std::min(MixerConst::kMaxVolume, *volume));
  if (minutes && *minutes > 0) {
    this->ends_at_ = now + *minutes * 60.0;
  } else {
    this->ends_at_.reset();
  }
  this->fade_.go(1.0f, MixerConst::kFadeInS);
}

void Mixer::stop() {
  std::lock_guard<std::mutex> g(this->lock_);
  // hushed (a turn said "stop the sound"): it is already silent, so its fade is short too, or it would swell back
  // in with the hush's end while still fading out (agy on #217)
  if (this->hush_.value == 0.0f || this->fade_.value == 0.0f) {
    this->fade_ = Ramp(0.0f);  // silent already (or never heard yet): gone now, no click
    this->loop_.reset();
    this->sound_id_.clear();
    this->hush_.value = this->hush_.target;
  } else {
    // going silent or coming back: fade with the hush, so it never swells back up past a trace
    const bool hushing = this->hush_.target == 0.0f || this->hush_.value < 1.0f;
    this->fade_.go(0.0f, hushing ? MixerConst::kHushS : MixerConst::kFadeOutS);
  }
  this->ends_at_.reset();
}

void Mixer::set_volume(int level) {
  std::lock_guard<std::mutex> g(this->lock_);
  this->volume_ = std::max(0, std::min(MixerConst::kMaxVolume, level));
}

std::string Mixer::sound_id() {
  std::lock_guard<std::mutex> g(this->lock_);
  return this->sound_id_;
}

int Mixer::volume() {
  std::lock_guard<std::mutex> g(this->lock_);
  return this->volume_;
}

std::optional<double> Mixer::ends_at() {
  std::lock_guard<std::mutex> g(this->lock_);
  return this->ends_at_;
}

bool Mixer::playing() {
  std::lock_guard<std::mutex> g(this->lock_);
  return !this->sound_id_.empty() && this->fade_.target > 0.0f;
}

// --------------------------------------------------------------------------------------------------------- ducking
float Mixer::duck_target_(double now) const {
  return (this->duck_on_ || now < this->ring_until_) ? std::pow(10.0f, -this->duck_db_ / 20.0f) : 1.0f;
}

void Mixer::set_duck(bool on, double now) {
  std::lock_guard<std::mutex> g(this->lock_);
  this->duck_on_ = on;
  this->duck_.go(this->duck_target_(now), MixerConst::kDuckS);
}

void Mixer::set_hush(bool on) {
  std::lock_guard<std::mutex> g(this->lock_);
  if (on && this->hush_.target != 0.0f)
    this->hush_.go(0.0f, MixerConst::kHushS);
  else if (!on && this->hush_.target != 1.0f)
    this->hush_.go(1.0f, MixerConst::kUnhushS);
  // no sleep sound: nothing to ramp, and render() may not run (an idle mixer), so the hush is where it is going: a
  // sound started in a turn starts silent, one started after it with its own fade-in only (agy on #217)
  if (!this->loop_ || (this->fade_.value == 0.0f && this->fade_.target == 0.0f))
    this->hush_.value = this->hush_.target;
}

bool Mixer::hushed() {
  std::lock_guard<std::mutex> g(this->lock_);
  return this->hush_.target == 0.0f;
}

void Mixer::set_duck_db(float db) {
  std::lock_guard<std::mutex> g(this->lock_);
  this->duck_db_ = std::max(0.0f, std::min(60.0f, db));
}

// ------------------------------------------------------------------------------------------------------------ ring
void Mixer::ring(double seconds, bool alarm, double now) {
  std::lock_guard<std::mutex> g(this->lock_);
  if (now >= this->ring_until_) {
    this->ring_phase_ = 0;
    this->alarm_ = alarm;
  } else if (alarm) {
    this->alarm_ = true;  // an alarm's sound wins over a timer's while both ring
  }
  this->ring_until_ = std::max(this->ring_until_, now + seconds);
}

void Mixer::stop_ring() {
  std::lock_guard<std::mutex> g(this->lock_);
  this->ring_until_ = 0.0;
}

void Mixer::hold_ring(bool held) {
  std::lock_guard<std::mutex> g(this->lock_);
  this->ring_held_ = held;
}

bool Mixer::ring_held() {
  std::lock_guard<std::mutex> g(this->lock_);
  return this->ring_held_;
}

bool Mixer::ringing(double now) {
  std::lock_guard<std::mutex> g(this->lock_);
  return now < this->ring_until_;
}

bool Mixer::alarm_sound() {
  std::lock_guard<std::mutex> g(this->lock_);
  return this->alarm_;
}

float Mixer::ring_sample_(uint64_t t) const {
  const uint64_t period = static_cast<uint64_t>(MixerConst::kRingPeriodS * this->rate_);
  const uint64_t tp = t % period;
  const float pos = static_cast<float>(tp) / static_cast<float>(this->rate_);
  const Note *notes = this->alarm_ ? kAlarmNotes : kTimerNotes;
  const size_t count = this->alarm_ ? sizeof(kAlarmNotes) / sizeof(Note) : sizeof(kTimerNotes) / sizeof(Note);
  const float note_s = this->alarm_ ? kAlarmNoteS : kTimerNoteS;
  const float gain = this->alarm_ ? kAlarmGain : kTimerGain;
  float out = 0.0f;
  for (size_t i = 0; i < count; i++) {
    const Note &n = notes[i];
    if (pos < n.start || pos >= n.start + note_s)
      continue;
    const float u = pos - n.start;
    const float env = std::min(1.0f, std::min(u, note_s - u) / 0.01f) * std::exp(-3.0f * u);
    out += gain * env * std::sin(6.2831853f * n.hz * static_cast<float>(tp) / static_cast<float>(this->rate_));
  }
  return out;
}

// ---------------------------------------------------------------------------------------------------------- output
bool Mixer::active(double now) {
  std::lock_guard<std::mutex> g(this->lock_);
  return this->speech_len_ > 0 || !this->cues_.empty() || now < this->ring_until_ ||
         (this->loop_ && (this->fade_.value > 0.0f || this->fade_.target > 0.0f));
}

void Mixer::render(int16_t *out, size_t n, double now) {
  std::lock_guard<std::mutex> g(this->lock_);
  if (this->scratch_.size() < n)
    this->scratch_.resize(n);
  std::vector<float> mix(n, 0.0f);
  // speech
  if (this->speech_len_ > 0) {
    const int16_t *buf = this->speech_.get();
    const size_t k = std::min(n, this->speech_len_);
    for (size_t i = 0; i < k; i++) {
      mix[i] += static_cast<float>(buf[this->speech_head_]) / 32768.0f;
      this->speech_head_ = (this->speech_head_ + 1) % this->speech_cap_;
    }
    this->speech_len_ -= k;
  }
  // cues, one after another
  size_t i = 0;
  while (i < n && !this->cues_.empty()) {
    Cue &c = this->cues_.front();
    if (c.gap > 0) {
      const size_t k = std::min(n - i, c.gap);
      c.gap -= k;
      i += k;
      continue;
    }
    const size_t k = std::min(n - i, c.pcm.size() - c.pos);
    for (size_t j = 0; j < k; j++)
      mix[i + j] += c.gain * static_cast<float>(c.pcm[c.pos + j]) / 32768.0f;
    c.pos += k;
    i += k;
    if (c.pos >= c.pcm.size())
      this->cues_.pop_front();
  }
  // the sleep sound, ducked during a turn and while a timer rings, hushed while someone may be talking
  const bool ring_on = now < this->ring_until_;
  const float want = this->duck_target_(now);
  if (want != this->duck_.target)
    this->duck_.go(want, MixerConst::kDuckS);
  if (this->ends_at_ && now >= *this->ends_at_ - MixerConst::kSleepFadeS && this->fade_.target > 0.0f) {
    this->fade_.go(0.0f, std::max(*this->ends_at_ - now, 0.5));
    this->ends_at_.reset();
  }
  if (this->loop_ && (this->fade_.value > 0.0f || this->fade_.target > 0.0f)) {
    this->loop_->read(this->scratch_.data(), n);
    const float vg = volume_gain(this->volume_);
    for (size_t j = 0; j < n; j++)
      mix[j] += this->scratch_[j] * this->fade_.step(this->rate_) * this->duck_.step(this->rate_) *
                this->hush_.step(this->rate_) * vg;
    if (this->fade_.value == 0.0f && this->fade_.target == 0.0f) {
      this->loop_.reset();
      this->sound_id_.clear();
      this->hush_.value = this->hush_.target;  // nothing left to ramp: no hush left half way (agy on #217)
    }
  } else {
    for (size_t j = 0; j < n; j++) {
      this->duck_.step(this->rate_);
      this->hush_.step(this->rate_);
    }
  }
  // the ring keeps its rhythm while held quiet
  if (ring_on) {
    if (!this->ring_held_)
      for (size_t j = 0; j < n; j++)
        mix[j] += this->ring_sample_(this->ring_phase_ + j);
    this->ring_phase_ += n;
  }
  for (size_t j = 0; j < n; j++) {
    float v = mix[j] * 32767.0f;
    v = v > 32767.0f ? 32767.0f : (v < -32768.0f ? -32768.0f : v);
    out[j] = static_cast<int16_t>(v);
  }
}

}  // namespace hs_core
