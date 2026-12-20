// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "homespeak.h"

#include <algorithm>
#include <cstdio>
#include <cstring>

#include <esp_heap_caps.h>
#include <esp_http_client.h>
#include <esp_mac.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <esp_wifi.h>
#include <lwip/ip_addr.h>
#include <mdns.h>

#include "sha256.h"
#include "esphome/components/audio/audio.h"
#include "esphome/components/network/util.h"
#include "esphome/core/application.h"
#include "esphome/core/log.h"

namespace esphome::homespeak {

static const char *const TAG = "homespeak";

static constexpr uint8_t kStoredVersion = 1;
static constexpr size_t kMicCap = 16000;               // 1 s of mic audio waiting for the main loop
static constexpr size_t kMaxSoundBytes = 4 * 1024 * 1024;  // a .nsnd from the server (PSRAM)
static constexpr double kSpeakerIdleS = 2.0;           // stop the speaker after this much silence
static constexpr int kUnauthorizedToPair = 3;          // 401s in a row before pairing again
static constexpr int kFailuresToFind = 5;              // failed connects before looking the server up again

HomespeakComponent::HomespeakComponent() : sat_(*this, mixer_, assets_) {}

double HomespeakComponent::now_() const { return static_cast<double>(esp_timer_get_time()) / 1e6; }

// ------------------------------------------------------------------------------------------------------------ setup
void HomespeakComponent::setup() {
  uint8_t mac[6];
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  this->hw_ = ::hs_core::device_id_from_mac(this->prefix_, mac);
  set_tls_pin(this->pin_);

  this->sat_.set_fw(this->model_ + "-" + this->fw_);
  this->sat_.set_board(this->model_);
  this->sat_.set_wake_words(this->wake_words_);
  this->sat_.set_aec(this->aec_);

  // The token and the server it came from. The device ID isn't stored: it comes from the MAC.
  this->pref_ = global_preferences->make_preference<Stored>(fnv1_hash("homespeak_pairing_v1"), true);
  Stored s{};
  if (this->pref_.load(&s) && s.version == kStoredVersion) {
    s.token[sizeof(s.token) - 1] = '\0';
    s.host[sizeof(s.host) - 1] = '\0';
    if (::hs_core::token_ok(s.token))
      this->token_ = s.token;
    if (s.host[0] != '\0' && s.port != 0)
      this->address_ = ::hs_core::ServerAddress{s.host, s.port};
  }
  // A server typed in the YAML wins over the one remembered.
  if (!this->server_.empty()) {
    auto a = ::hs_core::parse_server_url(this->server_);
    if (a.has_value())
      this->address_ = a;
  }

  this->speaker_->set_audio_stream_info(audio::AudioStreamInfo(16, 1, ::hs_core::kSampleRate));
  this->mic_source_->add_data_callback([this](const std::vector<uint8_t> &data) {
    if (!this->mic_on_.load())
      return;
    const size_t n = data.size() / 2;
    std::lock_guard<std::mutex> g(this->mic_lock_);
    int16_t chunk[160];
    for (size_t i = 0; i < n;) {
      const size_t k = std::min(n - i, sizeof(chunk) / sizeof(chunk[0]));
      std::memcpy(chunk, data.data() + 2 * i, 2 * k);
      this->mic_gain_.process(chunk, k);  // the boost for speech to text, limited so loud speech doesn't clip
      this->mic_buf_.insert(this->mic_buf_.end(), chunk, chunk + k);
      i += k;
    }
    while (this->mic_buf_.size() > kMicCap)
      this->mic_buf_.pop_front();
  });

  this->job_sem_ = xSemaphoreCreateCounting(32, 0);
  // The worker does TLS (downloads) and mDNS: it needs a real stack. The audio task only mixes.
  xTaskCreatePinnedToCore(&HomespeakComponent::worker_task_, "hs_worker", 12288, this, 3, nullptr, 0);
  xTaskCreatePinnedToCore(&HomespeakComponent::audio_task_, "hs_audio", 6144, this, 8, nullptr, 1);
}

void HomespeakComponent::dump_config() {
  ESP_LOGCONFIG(TAG,
                "Homespeak:\n"
                "  Device ID: %s\n"
                "  Model: %s, firmware %s\n"
                "  Server: %s\n"
                "  Certificate pin: %s\n"
                "  Mic gain: x%.1f (limited at -1 dBFS)\n"
                "  Paired: %s",
                this->hw_.c_str(), this->model_.c_str(), this->fw_.c_str(),
                this->server_.empty() ? "found over mDNS" : this->server_.c_str(),
                ::hs_core::short_pin_display(this->pin_).c_str(), this->mic_gain_.gain(),
                YESNO(!this->token_.empty()));
}

// ------------------------------------------------------------------------------------------------------- the loop
void HomespeakComponent::loop() {
  const double now = this->now_();

  if (this->muted_f_) {
    const bool m = this->muted_f_();
    if (m != this->sat_.muted())
      this->sat_.set_mute(m, now);
  }

  // Results from the worker.
  for (;;) {
    Result r;
    {
      std::lock_guard<std::mutex> g(this->job_lock_);
      if (this->results_.empty())
        break;
      r = std::move(this->results_.front());
      this->results_.pop_front();
    }
    this->handle_result_(r);
  }

  if (!network::is_connected()) {
    if (this->phase_ != Phase::WAIT_NETWORK) {
      ESP_LOGW(TAG, "Wi-Fi is down");
      this->wifi_drops_++;
      if (this->phase_ == Phase::CONNECTED)
        this->sat_.link_down(now);
      this->link_.close();
      this->set_phase_(Phase::WAIT_NETWORK);
    }
  } else {
    switch (this->phase_) {
      case Phase::WAIT_NETWORK:
        this->attempted_ = true;
        this->next_step_();
        break;
      case Phase::BACKOFF:
        if (now >= this->retry_at_) {
          if (this->after_backoff_ == Phase::FIND)
            this->start_find_();
          else
            this->next_step_();
        }
        break;
      case Phase::PAIRING: {
        WsLink::Event e;
        while (this->phase_ == Phase::PAIRING && this->link_.pop(e))
          this->handle_pair_event_(e);
        break;
      }
      case Phase::CONNECTING:
      case Phase::CONNECTED: {
        WsLink::Event e;
        while ((this->phase_ == Phase::CONNECTING || this->phase_ == Phase::CONNECTED) && this->link_.pop(e))
          this->handle_device_event_(e);
        break;
      }
      default:
        break;
    }
  }

  // Mic audio to the satellite (it sends frames only while a turn is open).
  {
    int16_t buf[640];
    for (;;) {
      size_t n = 0;
      {
        std::lock_guard<std::mutex> g(this->mic_lock_);
        while (n < 640 && !this->mic_buf_.empty()) {
          buf[n++] = this->mic_buf_.front();
          this->mic_buf_.pop_front();
        }
      }
      if (n == 0)
        break;
      this->sat_.mic(buf, n);
    }
  }

  if (now >= this->next_tick_) {
    this->next_tick_ = now + 1.0;
    this->sat_.tick(now);
    if (this->sat_.timer_active(now))
      this->seen_revision_ = ~this->sat_.revision();  // the timer LEDs count down: tell the YAML each second
  }

  // The speaker: stop it after a while with nothing to play (FutureProofHomes' mixer then lets music be).
  if (this->mixer_.active(now)) {
    this->audio_idle_since_ = now;
  } else if (now - this->audio_idle_since_ > kSpeakerIdleS && this->speaker_->is_running()) {
    this->speaker_->stop();
  }

  this->notify_state_();
}

void HomespeakComponent::set_phase_(Phase p) {
  this->phase_ = p;
  this->sat_.set_pairing(p == Phase::PAIRING || p == Phase::PAIR_STOPPED);
  this->sat_.set_offline(p != Phase::CONNECTED);
}

void HomespeakComponent::after_(double seconds, Phase then) {
  this->after_backoff_ = then;
  this->retry_at_ = this->now_() + seconds;
  this->set_phase_(Phase::BACKOFF);
}

// What to do next: find the server, pair with it, or connect.
void HomespeakComponent::next_step_() {
  if (!this->address_.has_value()) {
    this->start_find_();
  } else if (this->token_.empty()) {
    this->start_pairing_();
  } else {
    this->start_device_link_();
  }
}

void HomespeakComponent::start_find_() {
  if (!this->server_.empty()) {
    // A typed server is never looked up: this only happens when it didn't parse (the YAML checks it too).
    ESP_LOGE(TAG, "The server %s isn't wss://host[:port]: not connecting", this->server_.c_str());
    this->set_phase_(Phase::STOPPED);
    return;
  }
  ESP_LOGI(TAG, "Looking for Homespeak (_homespeak._tcp)");
  this->set_phase_(Phase::FIND);
  this->post_job_(Job{Job::MDNS, "", "", ""});
}

void HomespeakComponent::start_pairing_() {
  const std::string uri = ::hs_core::server_url(*this->address_) + "/v1/pair";
  ESP_LOGI(TAG, "Pairing as %s with %s", this->hw_.c_str(), uri.c_str());
  this->pair_code_.clear();
  this->link_.close();
  if (!this->link_.open(uri, "")) {
    this->after_(10, Phase::PAIRING);
    return;
  }
  this->set_phase_(Phase::PAIRING);
}

void HomespeakComponent::start_device_link_() {
  const std::string uri = ::hs_core::server_url(*this->address_) + "/v1/device?name=" + this->hw_;
  ESP_LOGI(TAG, "Connecting to %s", uri.c_str());  // the token goes in a header, never in the log
  this->link_.close();
  if (!this->link_.open(uri, "Authorization: Bearer " + this->token_ + "\r\n")) {
    this->link_lost_(true);
    return;
  }
  this->set_phase_(Phase::CONNECTING);
}

void HomespeakComponent::log_rejected_certificate_() {
  const std::string bad = take_rejected_certificate();
  if (!bad.empty())
    ESP_LOGE(TAG, "The server's certificate (%s) isn't the one built in (%s): not connecting", bad.c_str(),
             this->pin_.c_str());
}

// ---------------------------------------------------------------------------------------------------- pairing
void HomespeakComponent::handle_pair_event_(const WsLink::Event &e) {
  switch (e.type) {
    case WsLink::Event::CONNECTED:
      this->link_.send_text(::hs_core::pair_hello(this->hw_, this->model_ + "-" + this->fw_, this->model_));
      break;
    case WsLink::Event::TEXT: {
      const auto m = ::hs_core::parse_pair_message(e.data);
      using K = ::hs_core::PairMessage::Kind;
      if (m.kind == K::Ping) {
        this->link_.send_text("{\"t\":\"pong\"}");
      } else if (m.kind == K::Code) {
        this->pair_code_ = m.code;
        ESP_LOGI(TAG, "Pairing code %s, server pin %s: approve %s on Homespeak's Devices page", m.code.c_str(),
                 ::hs_core::short_pin_display(m.pin).c_str(), this->hw_.c_str());
        this->mixer_.clear_cues();
        this->sat_.say_code(m.code);
      } else if (m.kind == K::Ok) {
        const std::string why = ::hs_core::check_pair_ok(m, this->hw_, this->pin_);
        this->link_.close();
        if (!why.empty()) {
          ESP_LOGE(TAG, "Not keeping the pairing: %s", why.c_str());
          this->after_(60, Phase::PAIRING);
          return;
        }
        ESP_LOGI(TAG, "Paired: %s is device %s", this->hw_.c_str(), m.device.c_str());
        this->save_pairing_(m.token);
        this->start_device_link_();
      } else if (m.kind == K::Rejected) {
        this->link_.close();
        ESP_LOGW(TAG, "Pairing was rejected; press the Action button to try again");
        this->set_phase_(Phase::PAIR_STOPPED);
      } else if (m.kind == K::Expired) {
        this->link_.close();
        ESP_LOGI(TAG, "The pairing code expired; asking for a new one");
        this->after_(1, Phase::PAIRING);
      } else if (m.kind == K::Refused) {
        this->link_.close();
        ESP_LOGW(TAG, "Pairing refused (%s); trying again in a minute", m.reason.c_str());
        this->after_(60, Phase::PAIRING);
      }
      break;
    }
    case WsLink::Event::CLOSED_BY_SERVER:
      this->link_.close();
      if (e.code == 4010) {
        ESP_LOGW(TAG, "Pairing was rejected; press the Action button to try again");
        this->set_phase_(Phase::PAIR_STOPPED);
      } else if (e.code == 4011) {
        this->after_(1, Phase::PAIRING);
      } else {
        ESP_LOGW(TAG, "The pair link closed (%d)", e.code);
        this->after_(10, Phase::PAIRING);
      }
      break;
    case WsLink::Event::HTTP_STATUS:
      if (e.code == 429) {  // the server allows 5 pair links per address in 10 minutes
        ESP_LOGW(TAG, "Homespeak is limiting pairing attempts from this address; trying again in a minute");
        this->link_.close();
        this->after_(60, Phase::PAIRING);
        break;
      }
      ESP_LOGW(TAG, "The pair link got HTTP %d", e.code);
      [[fallthrough]];
    case WsLink::Event::DISCONNECTED:
      this->log_rejected_certificate_();
      this->link_.close();
      // Couldn't reach it (or the certificate wasn't the pinned one): after a few tries look the server up again.
      if (++this->failures_ >= kFailuresToFind && this->server_.empty()) {
        this->failures_ = 0;
        this->after_(10, Phase::FIND);
      } else {
        this->after_(10, Phase::PAIRING);
      }
      break;
    default:
      break;
  }
}

void HomespeakComponent::save_pairing_(const std::string &token) {
  this->token_ = token;
  this->failures_ = 0;
  this->unauthorized_ = 0;
  this->write_stored_();
}

void HomespeakComponent::forget_token_() {
  ESP_LOGW(TAG, "The token was refused; pairing again");
  this->token_.clear();
  this->write_stored_();
}

void HomespeakComponent::write_stored_() {
  Stored s{};
  s.version = kStoredVersion;
  std::strncpy(s.token, this->token_.c_str(), sizeof(s.token) - 1);
  // Remember a found server, not a typed one (the YAML has that).
  if (this->address_.has_value() && this->server_.empty()) {
    std::strncpy(s.host, this->address_->host.c_str(), sizeof(s.host) - 1);
    s.port = this->address_->port;
  }
  this->pref_.save(&s);
  global_preferences->sync();
}

// ------------------------------------------------------------------------------------------------ the device link
void HomespeakComponent::handle_device_event_(const WsLink::Event &e) {
  const double now = this->now_();
  switch (e.type) {
    case WsLink::Event::CONNECTED:
      ESP_LOGI(TAG, "Connected to Homespeak as %s", this->hw_.c_str());
      this->failures_ = 0;
      this->unauthorized_ = 0;
      this->set_phase_(Phase::CONNECTED);
      this->sat_.link_up(now);
      break;
    case WsLink::Event::TEXT:
      this->sat_.handle_text(e.data, now);
      break;
    case WsLink::Event::BINARY:
      this->sat_.handle_audio(reinterpret_cast<const uint8_t *>(e.data.data()), e.data.size());
      break;
    case WsLink::Event::HTTP_STATUS:
      if (e.code == 401) {
        this->unauthorized_++;
        ESP_LOGW(TAG, "Homespeak refused the token (%d of %d)", this->unauthorized_, kUnauthorizedToPair);
        if (this->unauthorized_ >= kUnauthorizedToPair) {
          this->link_.close();
          this->unauthorized_ = 0;
          this->forget_token_();
          this->after_(1, Phase::PAIRING);
          return;
        }
      } else {
        ESP_LOGW(TAG, "Homespeak answered HTTP %d", e.code);
      }
      this->link_lost_(true);
      break;
    case WsLink::Event::CLOSED_BY_SERVER:
      if (e.code == 4001) {
        ESP_LOGE(TAG, "Homespeak speaks another protocol version: this firmware needs updating");
        if (this->phase_ == Phase::CONNECTED)
          this->sat_.link_down(now);
        this->link_.close();
        this->set_phase_(Phase::STOPPED);
        return;
      }
      if (e.code == 4004) {
        if (this->phase_ == Phase::CONNECTED)
          this->sat_.link_down(now);
        this->link_.close();
        ESP_LOGW(TAG, "This device was removed on the Devices page; pairing again");
        this->token_.clear();
        this->write_stored_();
        this->after_(1, Phase::PAIRING);
        return;
      }
      ESP_LOGW(TAG, "Homespeak closed the link (%d)", e.code);
      this->link_lost_(this->phase_ != Phase::CONNECTED);
      break;
    case WsLink::Event::DISCONNECTED:
      this->log_rejected_certificate_();
      this->link_lost_(this->phase_ != Phase::CONNECTED);
      break;
  }
}

// The link dropped or never came up: wait (2, 5, 10, 30, 60 s) and try again; after a few failed connects look the
// server up again in case it moved.
void HomespeakComponent::link_lost_(bool count_failure) {
  if (this->phase_ == Phase::CONNECTED)
    this->sat_.link_down(this->now_());
  this->link_.close();
  if (count_failure)
    this->failures_++;
  static const double kDelays[] = {2, 5, 10, 30, 60};
  const int i = std::min(std::max(this->failures_ - 1, 0), 4);
  if (this->failures_ >= kFailuresToFind && this->server_.empty()) {
    this->failures_ = 0;
    this->after_(kDelays[i], Phase::FIND);
  } else {
    this->after_(kDelays[i], Phase::CONNECTING);
  }
}

// ----------------------------------------------------------------------------------------------------- actions
void HomespeakComponent::wake(const std::string &word) { this->sat_.wake(word, this->now_()); }

void HomespeakComponent::action_press() {
  if (this->phase_ == Phase::PAIR_STOPPED) {
    ESP_LOGI(TAG, "Trying to pair again");
    this->start_pairing_();
    return;
  }
  this->sat_.action_press(this->now_());
}

void HomespeakComponent::snooze() { this->sat_.snooze(this->now_()); }

void HomespeakComponent::say_pairing_code() {
  if (this->phase_ == Phase::PAIR_STOPPED) {
    this->start_pairing_();  // a new code, said when it comes
  } else if (this->phase_ == Phase::PAIRING && !this->pair_code_.empty()) {
    this->mixer_.clear_cues();
    this->sat_.say_code(this->pair_code_);
  }
  ESP_LOGI(TAG, "Device ID %s; %s", this->hw_.c_str(),
           this->token_.empty() ? "not paired" : "paired (to pair again, remove it on the Devices page)");
}

// ----------------------------------------------------------------------------------------- what the YAML reads
LedState HomespeakComponent::led_state() {
  if (this->phase_ == Phase::WAIT_NETWORK && !this->attempted_)
    return LedState::STARTING;
  return this->sat_.led_state(this->now_());
}
bool HomespeakComponent::wants_stop_word() { return this->sat_.wants_stop_word(this->now_()); }
bool HomespeakComponent::wants_duck() { return this->sat_.wants_duck(this->now_()); }
bool HomespeakComponent::timer_active() { return this->sat_.timer_active(this->now_()); }
LedTimer HomespeakComponent::first_timer() { return this->sat_.first_timer(this->now_()); }

void HomespeakComponent::notify_state_() {
  const double now = this->now_();
  const LedState led = this->led_state();
  const bool duck = this->sat_.wants_duck(now);
  const bool stop = this->sat_.wants_stop_word(now);
  const uint32_t rev = this->sat_.revision();
  if (rev == this->seen_revision_ && led == this->seen_led_ && duck == this->seen_duck_ && stop == this->seen_stop_)
    return;
  this->seen_revision_ = rev;
  this->seen_led_ = led;
  this->seen_duck_ = duck;
  this->seen_stop_ = stop;
  this->state_callbacks_.call();
}

// ------------------------------------------------------------------------------------------------- SatelliteIO
bool HomespeakComponent::send_text(const std::string &json) {
  return this->phase_ == Phase::CONNECTED && this->link_.send_text(json);
}

bool HomespeakComponent::send_binary(const uint8_t *data, size_t len) {
  return this->phase_ == Phase::CONNECTED && this->link_.send_binary(data, len);
}

void HomespeakComponent::fetch_sound(const std::string &id, const std::string &url, const std::string &hash) {
  // Only from the server we're connected to, over the same pinned TLS.
  bool same_origin = false;
  if (this->address_.has_value()) {
    const auto &a = *this->address_;
    const std::string host = a.host.find(':') != std::string::npos ? "[" + a.host + "]" : a.host;
    const std::string origin = "https://" + host + ":" + std::to_string(a.port) + "/";
    same_origin = url.compare(0, origin.size(), origin) == 0;
  }
  if (!same_origin) {
    ESP_LOGW(TAG, "Not fetching %s from another origin", id.c_str());
    Result r;
    r.type = Job::FETCH;
    r.id = id;
    std::lock_guard<std::mutex> g(this->job_lock_);
    this->results_.push_back(std::move(r));
    return;
  }
  this->post_job_(Job{Job::FETCH, id, url, hash});
}

void HomespeakComponent::generate_sound(const std::string &id) { this->post_job_(Job{Job::GENERATE, id, "", ""}); }

void HomespeakComponent::set_mic(bool on) {
  if (on == this->mic_on_.load())
    return;
  {
    std::lock_guard<std::mutex> g(this->mic_lock_);
    this->mic_buf_.clear();
    this->mic_gain_.reset();  // each turn starts at the full boost
  }
  this->mic_on_.store(on);
  if (on) {
    this->mic_source_->start();
  } else {
    this->mic_source_->stop();
  }
}

static const char *reset_name(esp_reset_reason_t r) {
  switch (r) {
    case ESP_RST_POWERON:
      return "power_on";
    case ESP_RST_EXT:
      return "external";
    case ESP_RST_SW:
      return "software";
    case ESP_RST_PANIC:
      return "panic";
    case ESP_RST_INT_WDT:
      return "interrupt_watchdog";
    case ESP_RST_TASK_WDT:
      return "task_watchdog";
    case ESP_RST_WDT:
      return "watchdog";
    case ESP_RST_DEEPSLEEP:
      return "deep_sleep";
    case ESP_RST_BROWNOUT:
      return "brownout";
    case ESP_RST_SDIO:
      return "sdio";
    default:
      return "unknown";
  }
}

bool HomespeakComponent::diag(::hs_core::DeviceDiag &out) {
  wifi_ap_record_t ap{};
  if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
    out.rssi = ap.rssi;
    char b[18];
    std::snprintf(b, sizeof(b), "%02x:%02x:%02x:%02x:%02x:%02x", ap.bssid[0], ap.bssid[1], ap.bssid[2], ap.bssid[3],
                  ap.bssid[4], ap.bssid[5]);
    out.bssid = b;
    out.channel = ap.primary;
  }
  out.reset = reset_name(esp_reset_reason());
  out.uptime_s = static_cast<uint32_t>(esp_timer_get_time() / 1000000);
  out.heap_free = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
  out.heap_min = heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL);
  out.psram_free = heap_caps_get_free_size(MALLOC_CAP_SPIRAM);
  out.wifi_drops = this->wifi_drops_;
  ESP_LOGI(TAG, "Health: Wi-Fi %d dBm on %s (channel %d), last reset %s, up %u s, heap %u (min %u), PSRAM %u, "
           "Wi-Fi drops %u",
           out.rssi.value_or(0), out.bssid.empty() ? "?" : out.bssid.c_str(), out.channel, out.reset.c_str(),
           static_cast<unsigned>(out.uptime_s), static_cast<unsigned>(out.heap_free),
           static_cast<unsigned>(out.heap_min), static_cast<unsigned>(out.psram_free),
           static_cast<unsigned>(out.wifi_drops));
  return true;
}

void HomespeakComponent::log(int level, const std::string &msg) {
  if (level >= 2) {
    ESP_LOGW(TAG, "%s", msg.c_str());
  } else if (level == 1) {
    ESP_LOGI(TAG, "%s", msg.c_str());
  } else {
    ESP_LOGD(TAG, "%s", msg.c_str());
  }
}

// ---------------------------------------------------------------------------------------------- the worker
void HomespeakComponent::post_job_(Job j) {
  {
    std::lock_guard<std::mutex> g(this->job_lock_);
    this->jobs_.push_back(std::move(j));
  }
  xSemaphoreGive(this->job_sem_);
}

void HomespeakComponent::handle_result_(Result &r) {
  const double now = this->now_();
  switch (r.type) {
    case Job::MDNS:
      if (this->phase_ != Phase::FIND)
        return;
      if (r.ok) {
        ESP_LOGI(TAG, "Found Homespeak at %s", ::hs_core::server_url(r.address).c_str());
        this->address_ = r.address;
        if (!this->token_.empty())
          this->write_stored_();
        this->next_step_();
      } else {
        ESP_LOGW(TAG, "No Homespeak with this firmware's certificate pin on the network; looking again in 10 s");
        this->after_(10, Phase::FIND);
      }
      break;
    case Job::FETCH:
      this->sat_.sound_fetched(r.id, r.ok ? r.blob : nullptr, r.ok ? r.len : 0, now);
      break;
    case Job::GENERATE:
      this->sat_.sound_generated(r.id, r.pcm, r.len, now);
      break;
  }
}

void HomespeakComponent::worker_task_(void *arg) {
  auto *self = static_cast<HomespeakComponent *>(arg);
  for (;;) {
    xSemaphoreTake(self->job_sem_, portMAX_DELAY);
    Job j;
    {
      std::lock_guard<std::mutex> g(self->job_lock_);
      if (self->jobs_.empty())
        continue;
      j = std::move(self->jobs_.front());
      self->jobs_.pop_front();
    }
    Result r = self->run_job_(j);
    std::lock_guard<std::mutex> g(self->job_lock_);
    self->results_.push_back(std::move(r));
  }
}

static std::string txt_value(const mdns_result_t *r, const char *key) {
  for (size_t i = 0; i < r->txt_count; i++) {
    if (r->txt[i].key != nullptr && std::strcmp(r->txt[i].key, key) == 0 && r->txt[i].value != nullptr)
      return std::string(r->txt[i].value, r->txt_value_len != nullptr ? r->txt_value_len[i] : std::strlen(r->txt[i].value));
  }
  return "";
}

HomespeakComponent::Result HomespeakComponent::run_job_(const Job &j) {
  Result r;
  r.type = j.type;
  r.id = j.id;
  switch (j.type) {
    case Job::MDNS: {
      mdns_result_t *results = nullptr;
      if (mdns_query_ptr("_homespeak", "_tcp", 3000, 8, &results) != ESP_OK || results == nullptr)
        return r;
      for (mdns_result_t *it = results; it != nullptr && !r.ok; it = it->next) {
        const std::string v = txt_value(it, "v"), pin = txt_value(it, "pin");
        if (!::hs_core::advert_matches(v, pin, this->pin_) || it->port == 0)
          continue;
        // Connect by address: .local names don't resolve through lwIP's getaddrinfo.
        for (mdns_ip_addr_t *a = it->addr; a != nullptr; a = a->next) {
          if (a->addr.type == ESP_IPADDR_TYPE_V4) {
            char buf[16];
            esp_ip4addr_ntoa(&a->addr.u_addr.ip4, buf, sizeof(buf));
            r.address.host = buf;
            r.address.port = it->port;
            r.ok = true;
            break;
          }
        }
      }
      mdns_query_results_free(results);
      return r;
    }
    case Job::FETCH: {
      esp_http_client_config_t cfg{};
      cfg.url = j.url.c_str();
      cfg.crt_bundle_attach = pin_tls_attach;
      cfg.skip_cert_common_name_check = true;
      cfg.timeout_ms = 10000;
      cfg.buffer_size = 2048;
      esp_http_client_handle_t c = esp_http_client_init(&cfg);
      if (c == nullptr)
        return r;
      if (esp_http_client_open(c, 0) == ESP_OK) {
        const int64_t len = esp_http_client_fetch_headers(c);
        const int status = esp_http_client_get_status_code(c);
        if (status == 200 && len > 0 && static_cast<size_t>(len) <= kMaxSoundBytes) {
          auto blob = ::hs_core::big_array<uint8_t>(static_cast<size_t>(len));
          size_t got = 0;
          while (blob && got < static_cast<size_t>(len)) {
            const int n = esp_http_client_read(c, reinterpret_cast<char *>(blob.get() + got),
                                               static_cast<int>(std::min<size_t>(len - got, 4096)));
            if (n <= 0)
              break;
            got += n;
          }
          if (blob && got == static_cast<size_t>(len)) {
            const std::string h = ::hs_core::sha256_hex(blob.get(), got);
            if (j.hash.empty() || (j.hash.size() <= h.size() && h.compare(0, j.hash.size(), j.hash) == 0)) {
              r.ok = true;
              r.blob = blob;
              r.len = got;
            } else {
              ESP_LOGW(TAG, "%s doesn't match its hash", j.id.c_str());
            }
          }
        } else {
          ESP_LOGW(TAG, "Fetching %s: HTTP %d, %lld bytes", j.id.c_str(), status, static_cast<long long>(len));
        }
      } else {
        this->log_rejected_certificate_();
      }
      esp_http_client_cleanup(c);
      return r;
    }
    case Job::GENERATE: {
      auto recipe = ::hs_core::recipe_for(j.id);
      if (recipe.has_value()) {
        size_t n = 0;
        r.pcm = ::hs_core::render_recipe(*recipe, 20.0f, ::hs_core::kSampleRate, n);
        r.len = r.pcm ? n : 0;
        r.ok = r.len > 0;
      }
      return r;
    }
  }
  return r;
}

// The speaker: render 20 ms at a time; play() blocks while the speaker's buffer is full, which paces this task.
void HomespeakComponent::audio_task_(void *arg) {
  auto *self = static_cast<HomespeakComponent *>(arg);
  int16_t buf[::hs_core::kFrameSamples];
  for (;;) {
    const double now = self->now_();
    if (!self->mixer_.active(now)) {
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    self->mixer_.render(buf, ::hs_core::kFrameSamples, now);
    const uint8_t *p = reinterpret_cast<const uint8_t *>(buf);
    size_t left = sizeof(buf);
    while (left > 0) {
      const size_t n = self->speaker_->play(p, left, pdMS_TO_TICKS(100));
      p += n;
      left -= n;
      if (n == 0 && !self->mixer_.active(self->now_()))
        break;
    }
  }
}

}  // namespace esphome::homespeak
