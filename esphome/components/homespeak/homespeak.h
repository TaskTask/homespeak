// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// The homespeak component: a Homespeak voice device on an ESPHome board (esphome/README.md).
//
// It finds Homespeak (a typed server, the one it paired with, or the _homespeak._tcp mDNS advert), pairs on
// /v1/pair if it has no token (the code said through the speaker and logged), keeps the token in flash, and holds a
// wss:// link to /v1/device?name=<device ID>. The protocol itself is satellite.*; this file is the board's side:
// the link and its retries, the microphone, the speaker, a worker task for slow jobs (mDNS, downloads, generating a
// sleep sound) and what the YAML reads for the LED ring.
#include <atomic>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <vector>

#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <freertos/task.h>

#include "micgain.h"
#include "mixer.h"
#include "pairing.h"
#include "satellite.h"
#include "sounds.h"
#include "esphome/components/microphone/microphone_source.h"
#include "esphome/components/speaker/speaker.h"
#include "esphome/core/automation.h"
#include "esphome/core/component.h"
#include "esphome/core/helpers.h"
#include "esphome/core/preferences.h"
#include "ws_link.h"

namespace esphome::homespeak {

using LedState = ::hs_core::LedState;
using LedTimer = ::hs_core::LedTimer;

class HomespeakComponent : public Component, public ::hs_core::SatelliteIO {
 public:
  HomespeakComponent();
  float get_setup_priority() const override { return setup_priority::AFTER_WIFI; }
  void setup() override;
  void loop() override;
  void dump_config() override;

  // ---- configuration (codegen)
  void set_device_prefix(const std::string &p) { this->prefix_ = p; }
  void set_model(const std::string &m) { this->model_ = m; }
  void set_pin(const std::string &p) { this->pin_ = p; }
  void set_server(const std::string &s) { this->server_ = s; }
  void set_firmware_version(const std::string &v) { this->fw_ = v; }
  void set_aec(bool aec) { this->aec_ = aec; }
  void set_mic_gain(float gain) { this->mic_gain_.set_gain(gain); }
  void add_wake_word(const std::string &w) { this->wake_words_.push_back(w); }
  void set_microphone_source(microphone::MicrophoneSource *m) { this->mic_source_ = m; }
  void set_speaker(speaker::Speaker *s) { this->speaker_ = s; }
  void set_muted_lambda(std::function<bool()> &&f) { this->muted_f_ = std::move(f); }
  void set_assets(const uint8_t *blob, size_t len) { this->assets_.set(blob, len); }
  void add_on_state_callback(std::function<void()> &&cb) { this->state_callbacks_.add(std::move(cb)); }

  // ---- actions (the YAML: wake words and the Action button)
  void wake(const std::string &word);
  void action_press();
  void snooze();
  void say_pairing_code();

  // ---- what the YAML reads (the LED ring, ducking, the stop word)
  LedState led_state();
  bool started() const { return this->attempted_; }
  bool wants_stop_word();
  bool wants_duck();
  bool timer_active();
  LedTimer first_timer();
  const std::string &device_id() const { return this->hw_; }

  // ---- SatelliteIO
  bool send_text(const std::string &json) override;
  bool send_binary(const uint8_t *data, size_t len) override;
  void fetch_sound(const std::string &id, const std::string &url, const std::string &hash) override;
  void generate_sound(const std::string &id) override;
  void set_mic(bool on) override;
  void log(int level, const std::string &msg) override;
  bool diag(::hs_core::DeviceDiag &out) override;

 protected:
  enum class Phase : uint8_t {
    WAIT_NETWORK,  // no Wi-Fi yet
    FIND,          // looking for the server (mDNS)
    PAIRING,       // the pair link is open
    PAIR_STOPPED,  // rejected: waits for the Action button
    CONNECTING,    // the device link is opening
    CONNECTED,
    BACKOFF,       // waiting to try again
    STOPPED,       // the server speaks another protocol major: wait for new firmware
  };
  struct Stored {
    uint8_t version;
    char token[129];
    char host[65];
    uint16_t port;
  };
  struct Job {
    enum Type { MDNS, FETCH, GENERATE } type;
    std::string id, url, hash;
  };
  struct Result {
    Job::Type type;
    std::string id;
    bool ok = false;
    ::hs_core::ServerAddress address;
    std::shared_ptr<uint8_t> blob;
    size_t len = 0;
    std::shared_ptr<int16_t> pcm;
  };

  double now_() const;
  void set_phase_(Phase p);
  void after_(double seconds, Phase then);
  void next_step_();
  void start_find_();
  void start_pairing_();
  void start_device_link_();
  void handle_pair_event_(const WsLink::Event &e);
  void handle_device_event_(const WsLink::Event &e);
  void link_lost_(bool count_failure);
  void save_pairing_(const std::string &token);
  void forget_token_();
  void write_stored_();
  void log_rejected_certificate_();
  void handle_result_(Result &r);
  void post_job_(Job j);
  static void worker_task_(void *arg);
  static void audio_task_(void *arg);
  Result run_job_(const Job &j);
  void notify_state_();

  // configuration
  std::string prefix_, model_, pin_, server_, fw_ = "dev";
  bool aec_ = false;
  std::vector<std::string> wake_words_;
  microphone::MicrophoneSource *mic_source_ = nullptr;
  speaker::Speaker *speaker_ = nullptr;
  std::function<bool()> muted_f_;
  ::hs_core::Assets assets_;
  CallbackManager<void()> state_callbacks_;

  // state
  std::string hw_;
  ::hs_core::Mixer mixer_;
  ::hs_core::Satellite sat_;
  Phase phase_ = Phase::WAIT_NETWORK;
  Phase after_backoff_ = Phase::FIND;
  double retry_at_ = 0.0;
  int failures_ = 0;
  int unauthorized_ = 0;
  bool attempted_ = false;
  std::optional<::hs_core::ServerAddress> address_;
  std::string token_;
  std::string pair_code_;
  bool pair_done_ = false;
  WsLink link_;
  ESPPreferenceObject pref_;
  double next_tick_ = 0.0;
  double audio_idle_since_ = 0.0;
  uint32_t seen_revision_ = 0;
  LedState seen_led_ = LedState::STARTING;
  bool seen_duck_ = false, seen_stop_ = false;

  // mic samples from the mic task, read by the main loop
  std::mutex mic_lock_;
  std::deque<int16_t> mic_buf_;
  ::hs_core::MicGain mic_gain_;  // under mic_lock_
  uint32_t wifi_drops_ = 0;
  std::atomic<bool> mic_on_{false};

  // the worker task
  std::mutex job_lock_;
  std::deque<Job> jobs_;
  std::deque<Result> results_;
  SemaphoreHandle_t job_sem_ = nullptr;
};

class StateChangeTrigger : public Trigger<> {
 public:
  explicit StateChangeTrigger(HomespeakComponent *parent) {
    parent->add_on_state_callback([this]() { this->trigger(); });
  }
};

}  // namespace esphome::homespeak
