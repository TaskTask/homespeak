// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "homespeak.h"

#include <algorithm>
#include <cstdio>
#include <cstring>

#include <esp_heap_caps.h>
#include <esp_http_client.h>
#include <esp_mac.h>
#include <esp_netif.h>
#include <esp_ota_ops.h>
#include <esp_sntp.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <esp_wifi.h>
#include <lwip/ip_addr.h>
#include <mdns.h>
#include <nvs.h>
#include <sys/time.h>

#include "fw_offer.h"
#include "sha256.h"
#include "esphome/components/audio/audio.h"
#include "esphome/components/network/util.h"
#include "esphome/core/application.h"
#include "esphome/core/log.h"

namespace esphome::homespeak {

static const char *const TAG = "homespeak";

static constexpr uint8_t kStoredVersion = 1;
static constexpr size_t kMicCap = 16000;               // 1 s of mic audio waiting for the main loop (PSRAM)
static constexpr size_t kMicCapInternal = 2560;        // 160 ms, if there is no PSRAM
static constexpr size_t kMaxSoundBytes = 4 * 1024 * 1024;  // a .nsnd from the server (PSRAM)
static constexpr double kSpeakerIdleS = 2.0;           // stop the speaker after this much silence
static constexpr int kUnauthorizedToPair = 3;          // 401s in a row before pairing again

HomespeakComponent::HomespeakComponent() : sat_(*this, mixer_, assets_) {}

// Firmware updates (fw.offer): NVS namespace, the variant this build is, and how long fw.result gets to go out
// before the restart.
#ifndef HOMESPEAK_FW_BUILD
#define HOMESPEAK_FW_BUILD 0u
#endif
static constexpr const char *kFwNvs = "hs_fw";
static constexpr const char *kFwVariant = "std";
static constexpr double kFwRestartDelayS = 1.5;
// A new image is confirmed after this long connected to Homespeak without a break, and rolled back if that hasn't
// happened this long after boot (the screens' numbers, homespeak-hardware docs/ota-rollback.md). A crash or a
// watchdog reset before then rolls back too: the bootloader never boots an unconfirmed image twice.
static constexpr double kFwStableS = 60.0;
static constexpr double kFwDeadlineS = 300.0;

// The timers and the server clock kept across restarts (#28): one JSON blob in its own NVS namespace, written (and
// committed) whenever it changes, so a power cut straight after a timer is set still has it.
static constexpr const char *kStateNvs = "hs_state";
static constexpr size_t kStateMax = 4096;
// A wall clock before this (2025-01-01) was never set: a power-on with no SNTP and no server yet.
static constexpr time_t kWallValid = 1735689600;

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
#ifdef USE_HOMESPEAK_MEDIA
  if (this->media_player_ != nullptr)
    this->sat_.set_media(this->media_caps_);  // 1.9: caps.media in hello (none without a player)
#endif

  {
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t st;
    this->fw_on_trial_ = running != nullptr && esp_ota_get_state_partition(running, &st) == ESP_OK &&
                         st == ESP_OTA_IMG_PENDING_VERIFY;
    if (this->fw_on_trial_)
      ESP_LOGW(TAG, "New firmware on trial: confirmed after %.0f s connected to Homespeak, else rolled back at %.0f s",
               kFwStableS, kFwDeadlineS);
  }
  // An update from Homespeak that didn't confirm: the bootloader brought back this image, and the version that
  // failed is in NVS (written before the restart into it). Kept until the next update replaces it.
  {
    nvs_handle_t h;
    if (nvs_open(kFwNvs, NVS_READWRITE, &h) == ESP_OK) {
      char trying[64] = {0};
      size_t n = sizeof(trying);
      const std::string running = this->model_ + "-" + this->fw_;
      if (nvs_get_str(h, "trying", trying, &n) == ESP_OK && running != trying &&
          esp_ota_get_last_invalid_partition() != nullptr) {
        this->fw_rolled_back_from_ = trying;
        ESP_LOGW(TAG, "Rolled back: %s didn't confirm; running %s again", trying, running.c_str());
      }
      nvs_close(h);
    }
  }

  // The timers from before this restart (#28): they ring with the server down once the clock is known.
  {
    nvs_handle_t h;
    if (nvs_open(kStateNvs, NVS_READONLY, &h) == ESP_OK) {
      size_t n = 0;
      if (nvs_get_blob(h, "timers", nullptr, &n) == ESP_OK && n > 0 && n <= kStateMax) {
        std::string blob(n, '\0');
        if (nvs_get_blob(h, "timers", blob.data(), &n) == ESP_OK)
          this->sat_.restore(blob, this->now_());
      }
      nvs_close(h);
    }
  }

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
  // The mic ring: 1 s in PSRAM; without PSRAM a small one in internal RAM (160 ms), never an abort.
  this->mic_ring_ = static_cast<int16_t *>(heap_caps_malloc(kMicCap * 2, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  this->mic_cap_ = kMicCap;
  if (this->mic_ring_ == nullptr) {
    this->mic_cap_ = kMicCapInternal;
    this->mic_ring_ = static_cast<int16_t *>(heap_caps_malloc(kMicCapInternal * 2, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    if (this->mic_ring_ == nullptr)
      this->mic_cap_ = 0;
    ESP_LOGW(TAG, "No PSRAM for the mic ring: %u ms in internal RAM", static_cast<unsigned>(this->mic_cap_ / 16));
  }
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
      for (size_t j = 0; j < k && this->mic_cap_ > 0; j++) {
        if (this->mic_len_ == this->mic_cap_) {  // full: the oldest goes (the loop fell behind)
          this->mic_head_ = (this->mic_head_ + 1) % this->mic_cap_;
          this->mic_len_--;
        }
        this->mic_ring_[(this->mic_head_ + this->mic_len_) % this->mic_cap_] = chunk[j];
        this->mic_len_++;
      }
      i += k;
    }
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
  // what was going on when internal RAM was lowest (diag.heap_min_during, 1.13): cheap, a few heaps' counters
  this->sat_.note_heap_min(static_cast<uint32_t>(heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL)), now);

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

  this->firmware_loop_(now);

  if (!network::is_connected()) {
    if (this->phase_ != Phase::WAIT_NETWORK) {
      ESP_LOGW(TAG, "Wi-Fi is down");
      this->wifi_drops_++;
      if (this->phase_ == Phase::CONNECTED)
        this->sat_.link_down(now, "wifi");
      this->link_.close();
      this->set_phase_(Phase::WAIT_NETWORK);
    }
  } else {
    switch (this->phase_) {
      case Phase::WAIT_NETWORK:
        this->attempted_ = true;
        this->sntp_prefer_gateway_();
        this->next_step_();
        break;
      case Phase::BACKOFF:
        if (now >= this->retry_at_ && WsLink::closing()) {
          // the last link is still being torn down: one TLS session at a time, but not forever (#166)
          if (this->closing_since_ <= 0.0)
            this->closing_since_ = now;
          if (now - this->closing_since_ > ::hs_core::Reconnect::kReapStuckS) {
            ESP_LOGE(TAG, "The last link's teardown has been stuck for %.0f s: giving it up and connecting anyway",
                     now - this->closing_since_);
            WsLink::abandon_closing();
            this->closing_since_ = 0.0;
          } else {
            this->retry_at_ = now + 0.25;
          }
        } else if (now >= this->retry_at_) {
          this->closing_since_ = 0.0;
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
        this->link_watchdog_(now);
        break;
      }
      case Phase::FIND:
        if (now - this->phase_since_ > ::hs_core::Reconnect::kFindTimeoutS) {
          ESP_LOGW(TAG, "The mDNS lookup didn't answer in %.0f s", now - this->phase_since_);
          this->find_failed_();
        }
        break;
      default:
        break;
    }
  }

  // Mic audio to the satellite: it keeps the pre-roll while idle and sends frames from a wake and in a turn (#82).
  // At most kMicChunksPerLoop pieces (320 ms of audio) and about 30 ms a pass: a slow link sends less each pass and
  // the board's ring holds the rest (or drops its oldest), never holding the loop (#137).
  {
    int16_t buf[640];
    const uint32_t started = millis();
    for (int chunk = 0; chunk < kMicChunksPerLoop && millis() - started < 30; chunk++) {
      size_t n = 0;
      {
        std::lock_guard<std::mutex> g(this->mic_lock_);
        while (n < 640 && this->mic_len_ > 0) {
          buf[n++] = this->mic_ring_[this->mic_head_];
          this->mic_head_ = (this->mic_head_ + 1) % this->mic_cap_;
          this->mic_len_--;
        }
      }
      if (n == 0)
        break;
      this->sat_.mic(buf, n);
    }
  }
  this->sat_.pump_pre();  // a wake's pre-roll, a piece per loop

  if (now >= this->next_tick_) {
    this->next_tick_ = now + 1.0;
    // No wall clock yet (a power-on): take the server's, so the RTC carries it through a software, panic or
    // watchdog restart and kept timers can ring after one with the server down (#28).
    if (this->sat_.clock_known() && !this->wall_time().has_value()) {
      const double t = now + this->sat_.server_offset();
      if (t >= static_cast<double>(kWallValid)) {
        struct timeval tv;
        tv.tv_sec = static_cast<time_t>(t);
        tv.tv_usec = static_cast<suseconds_t>((t - static_cast<double>(tv.tv_sec)) * 1e6);
        settimeofday(&tv, nullptr);
        ESP_LOGI(TAG, "Clock set from Homespeak's");
      }
    }
    this->sat_.tick(now);
#ifdef USE_HOMESPEAK_MEDIA
    this->media_loop_(now);
#endif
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

// The wall clock (#28) asks the LAN gateway first, which serves NTP on most home routers (and is what DHCP hands out
// for it), with pool.ntp.org behind it: a power cut that took the internet down too still gets the time once the
// router is back. Set at each connect, as the gateway may differ; only when the yaml has an sntp clock running.
// lwip's own DHCP option 42 path is not used: it clears every server it didn't get from DHCP, so no fallback.
void HomespeakComponent::sntp_prefer_gateway_() {
  if (!esp_sntp_enabled())
    return;
  esp_netif_t *nif = esp_netif_get_default_netif();
  esp_netif_ip_info_t ip{};
  if (nif == nullptr || esp_netif_get_ip_info(nif, &ip) != ESP_OK || ip.gw.addr == 0) {
    ESP_LOGD(TAG, "No gateway address; SNTP keeps its servers");
    return;
  }
  ip_addr_t gw = IPADDR4_INIT(ip.gw.addr);
  esp_sntp_setserver(0, &gw);                    // copied by lwip
  esp_sntp_setservername(1, "pool.ntp.org");     // a literal: lwip keeps the pointer
  esp_sntp_restart();
  ESP_LOGI(TAG, "SNTP: the gateway " IPSTR " first, pool.ntp.org after it", IP2STR(&ip.gw));
}

void HomespeakComponent::set_phase_(Phase p) {
  if (p != this->phase_)
    this->phase_since_ = this->now_();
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
      if (++this->failures_ >= ::hs_core::Reconnect::kFailuresToFind && this->server_.empty()) {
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
      this->sat_.link_up(now);  // the hello first
      this->fw_state_sent_.clear();
      this->fw_state_due_ = 0.0;  // then fw.state, from the loop
      break;
    case WsLink::Event::TEXT:
      if (e.data.find("\"t\":\"fw.") != std::string::npos) {
        this->firmware_message_(e.data, now);
      } else {
        this->sat_.handle_text(e.data, now);
      }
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
          this->sat_.link_down(now, "server 4001");
        this->link_.close();
        this->set_phase_(Phase::STOPPED);
        return;
      }
      if (e.code == 4004) {
        if (this->phase_ == Phase::CONNECTED)
          this->sat_.link_down(now, "server 4004");
        this->link_.close();
        ESP_LOGW(TAG, "This device was removed on the Devices page; pairing again");
        this->token_.clear();
        this->write_stored_();
        this->after_(1, Phase::PAIRING);
        return;
      }
      ESP_LOGW(TAG, "Homespeak closed the link (%d)", e.code);
      this->link_lost_(this->phase_ != Phase::CONNECTED, "server " + std::to_string(e.code));
      break;
    case WsLink::Event::DISCONNECTED:
      this->log_rejected_certificate_();
      if (this->phase_ == Phase::CONNECTED)
        ESP_LOGW(TAG, "The link dropped: %s", e.data.empty() ? "no reason given" : e.data.c_str());
      this->link_lost_(this->phase_ != Phase::CONNECTED, e.data.empty() ? "disconnected" : e.data);
      break;
  }
}

// The link dropped or never came up: wait (2, 5, 10, 30, 60 s) and try again, forever; after a few failed connects
// look the server up again in case it moved (reconnect.h, #166).
void HomespeakComponent::link_lost_(bool count_failure, const std::string &why) {
  if (this->phase_ == Phase::CONNECTED)
    this->sat_.link_down(this->now_(), why);
  this->link_.close();
  this->dead_since_ = 0.0;
  const auto r = ::hs_core::Reconnect::link_lost(this->failures_, count_failure, this->server_.empty());
  this->after_(r.delay_s, r.find ? Phase::FIND : Phase::CONNECTING);
}

// Nothing may leave the link waiting for an event that never comes (#166): a connect that doesn't answer, or a link
// the client says is down with no event to say so, counts as a failed attempt and the backoff goes on.
void HomespeakComponent::link_watchdog_(double now) {
  if (this->phase_ == Phase::CONNECTING) {
    if (now - this->phase_since_ > ::hs_core::Reconnect::kConnectTimeoutS) {
      ESP_LOGW(TAG, "No answer from Homespeak in %.0f s; trying again", now - this->phase_since_);
      this->link_lost_(true);
    }
    return;
  }
  if (this->phase_ != Phase::CONNECTED)
    return;
  if (this->link_.connected()) {
    this->dead_since_ = 0.0;
    return;
  }
  if (this->dead_since_ <= 0.0)
    this->dead_since_ = now;
  if (now - this->dead_since_ > ::hs_core::Reconnect::kDeadLinkS) {
    ESP_LOGW(TAG, "The link is down but nothing said so; connecting again");
    this->link_lost_(false, "silent");
  }
}

// The mDNS lookup found nothing: back to the known address if there is one, never round the lookup alone (#166:
// the server's advert may be off).
void HomespeakComponent::find_failed_() {
  const auto r = ::hs_core::Reconnect::find_failed(this->address_.has_value());
  if (r.find) {
    ESP_LOGW(TAG, "No Homespeak with this firmware's certificate pin on the network; looking again in %.0f s",
             r.delay_s);
    this->after_(r.delay_s, Phase::FIND);
  } else {
    ESP_LOGW(TAG, "No Homespeak advert on the network; trying %s again in %.0f s",
             ::hs_core::server_url(*this->address_).c_str(), r.delay_s);
    this->after_(r.delay_s, Phase::CONNECTING);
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

// ------------------------------------------------------------------------------------------------------- music
uint8_t HomespeakComponent::media_duck_db() {
  return static_cast<uint8_t>(std::min(255, this->sat_.media_duck_db(this->now_())));
}

#ifdef USE_HOMESPEAK_MEDIA
void HomespeakComponent::media_loop_(double now) {
  // The player's state, as media.state (protocol 1.9). An announcement (Home Assistant's, over the music) says
  // nothing about the music.
  if (this->media_player_ == nullptr || !this->sat_.has_media())
    return;
  const auto st = this->media_player_->state;
  if (st == this->seen_media_)
    return;
  this->seen_media_ = st;
  switch (st) {
    case media_player::MEDIA_PLAYER_STATE_PLAYING:
      this->sat_.media_state(::hs_core::MediaState::PLAYING, now);
      break;
    case media_player::MEDIA_PLAYER_STATE_PAUSED:
      this->sat_.media_state(::hs_core::MediaState::PAUSED, now);
      break;
    case media_player::MEDIA_PLAYER_STATE_ANNOUNCING:
      break;
    default:
      this->sat_.media_state(::hs_core::MediaState::STOPPED, now);
      break;
  }
}
#endif

void HomespeakComponent::media_play(const std::string &url) {
#ifdef USE_HOMESPEAK_MEDIA
  if (this->media_player_ == nullptr)
    return;
  // Only the server's own stream, on the host the link came in on (protocol 1.9; sounds.h media_url_ok). Plain
  // http on the server's plain port: the media source needn't open a second TLS session.
  if (!this->address_.has_value() || !::hs_core::media_url_ok(url, this->address_->host)) {
    ESP_LOGW(TAG, "Not playing music from another host");
    this->sat_.media_state(::hs_core::MediaState::ERROR, this->now_(), "not the server's URL");
    return;
  }
  ESP_LOGI(TAG, "Music: playing the server's stream");
  this->media_player_->make_call().set_media_url(url).perform();
  // A new stream while one plays (a skip): the player may say PLAYING throughout, so no change would ever be seen
  // and the music would stay "buffering" until the start timeout stopped it. Read its state afresh next loop.
  this->seen_media_ = media_player::MEDIA_PLAYER_STATE_NONE;
#else
  (void) url;
#endif
}

void HomespeakComponent::media_pause() {
#ifdef USE_HOMESPEAK_MEDIA
  if (this->media_player_ != nullptr)
    this->media_player_->make_call().set_command(media_player::MEDIA_PLAYER_COMMAND_PAUSE).perform();
#endif
}

void HomespeakComponent::media_resume() {
#ifdef USE_HOMESPEAK_MEDIA
  if (this->media_player_ != nullptr)
    this->media_player_->make_call().set_command(media_player::MEDIA_PLAYER_COMMAND_PLAY).perform();
#endif
}

void HomespeakComponent::media_stop() {
#ifdef USE_HOMESPEAK_MEDIA
  if (this->media_player_ != nullptr)
    this->media_player_->make_call().set_command(media_player::MEDIA_PLAYER_COMMAND_STOP).perform();
#endif
}

// ------------------------------------------------------------------------------------------------- SatelliteIO
bool HomespeakComponent::send_text(const std::string &json) {
  return this->phase_ == Phase::CONNECTED && this->link_.send_text(json);
}

bool HomespeakComponent::send_binary(const uint8_t *data, size_t len) {
  return this->phase_ == Phase::CONNECTED && this->link_.send_binary(data, len);
}

void HomespeakComponent::fetch_sound(const std::string &id, const std::string &url, const std::string &hash) {
  // Only from the server we're connected to, over the same pinned TLS (protocol 1.8: a rule, sounds.h).
  const bool same_origin =
      this->address_.has_value() && ::hs_core::sound_url_ok(url, this->address_->host, this->address_->port);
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

void HomespeakComponent::save_state(const std::string &blob) {
  if (blob.size() > kStateMax) {
    ESP_LOGW(TAG, "Kept timers: %u bytes is too big to keep", static_cast<unsigned>(blob.size()));
    return;
  }
  nvs_handle_t h;
  if (nvs_open(kStateNvs, NVS_READWRITE, &h) != ESP_OK) {
    ESP_LOGW(TAG, "Kept timers: NVS won't open");
    return;
  }
  if (nvs_set_blob(h, "timers", blob.data(), blob.size()) != ESP_OK || nvs_commit(h) != ESP_OK)
    ESP_LOGW(TAG, "Kept timers: the write failed");
  nvs_close(h);
}

std::optional<double> HomespeakComponent::wall_time() {
  struct timeval tv;
  if (gettimeofday(&tv, nullptr) != 0 || tv.tv_sec < kWallValid)
    return std::nullopt;
  return static_cast<double>(tv.tv_sec) + static_cast<double>(tv.tv_usec) / 1e6;
}

void HomespeakComponent::generate_sound(const std::string &id) { this->post_job_(Job{Job::GENERATE, id, "", ""}); }

// PSRAM only: internal RAM is what Wi-Fi, TLS and the audio tasks live on (about 38 KB free once linked), and a
// plain new/malloc of the 48 KB pre-roll ring came from there and aborted (build d1d1b49).
void *HomespeakComponent::alloc_big(size_t bytes) { return heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT); }

void HomespeakComponent::free_big(void *p) { heap_caps_free(p); }

void HomespeakComponent::set_mic(bool on) {
  if (on == this->mic_on_.load())
    return;
  {
    std::lock_guard<std::mutex> g(this->mic_lock_);
    this->mic_head_ = 0;
    this->mic_len_ = 0;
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
  out.heap_largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL);
  out.psram_free = heap_caps_get_free_size(MALLOC_CAP_SPIRAM);
  out.wifi_drops = this->wifi_drops_;
  ESP_LOGI(TAG, "Health: Wi-Fi %d dBm on %s (channel %d), last reset %s, up %u s, heap %u (min %u, largest %u), "
           "PSRAM %u, Wi-Fi drops %u",
           out.rssi.value_or(0), out.bssid.empty() ? "?" : out.bssid.c_str(), out.channel, out.reset.c_str(),
           static_cast<unsigned>(out.uptime_s), static_cast<unsigned>(out.heap_free),
           static_cast<unsigned>(out.heap_min), static_cast<unsigned>(out.heap_largest),
           static_cast<unsigned>(out.psram_free),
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
        this->find_failed_();
      }
      break;
    case Job::FETCH:
      this->sat_.sound_fetched(r.id, r.ok ? r.blob : nullptr, r.ok ? r.len : 0, now, r.sha256, r.ok);
      break;
    case Job::GENERATE:
      this->sat_.sound_generated(r.id, r.pcm, r.len, now);
      break;
    case Job::FIRMWARE:
      this->fw_active_ = false;
      if (r.ok) {
        ESP_LOGI(TAG, "Firmware %s written and checked; restarting into it", this->fw_offer_.version.c_str());
        this->send_text(::hs_core::fw_result_json(r.id, true));
        this->fw_restart_at_ = now + kFwRestartDelayS;
      } else {
        ESP_LOGW(TAG, "Firmware update failed: %s", r.error.c_str());
        this->send_text(::hs_core::fw_result_json(r.id, false, r.error));
      }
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
            if (::hs_core::sound_hash_ok(j.hash, h) && ::hs_core::parse_nsnd(blob.get(), got, true)) {
              r.ok = true;  // the hash and the CRC are checked here, on the worker, not on the loop (#137)
              r.blob = blob;
              r.len = got;
              r.sha256 = h;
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
    case Job::FIRMWARE:
      return this->run_firmware_(j);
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

// ------------------------------------------------------------------------------------------- firmware updates
std::string HomespeakComponent::fw_state_() const {
  const esp_partition_t *running = esp_ota_get_running_partition();
  esp_ota_img_states_t st;
  std::string ota = "unknown";
  if (running != nullptr && esp_ota_get_state_partition(running, &st) == ESP_OK) {
    if (st == ESP_OTA_IMG_VALID) ota = "valid";
    else if (st == ESP_OTA_IMG_PENDING_VERIFY) ota = "pending";
    else if (st == ESP_OTA_IMG_NEW) ota = "new";
    else if (st == ESP_OTA_IMG_UNDEFINED) ota = "usb";
  }
  return ::hs_core::fw_state_json(this->model_ + "-" + this->fw_, ota, this->fw_rolled_back_from_);
}

static uint32_t fw_build_floor(uint32_t own) {
  nvs_handle_t h;
  if (nvs_open(kFwNvs, NVS_READWRITE, &h) != ESP_OK)
    return UINT32_MAX;  // can't read the floor: refuse every offer rather than forget it
  uint32_t floor = 0;
  nvs_get_u32(h, "floor", &floor);
  nvs_close(h);
  return std::max(floor, own);
}

void HomespeakComponent::firmware_message_(const std::string &json, double now) {
  const std::string cancel = ::hs_core::fw_cancel_id(json);
  if (!cancel.empty()) {
    if (this->fw_active_ && cancel == this->fw_offer_.id)
      this->fw_cancel_ = true;
    return;
  }
  const esp_partition_t *slot = esp_ota_get_next_update_partition(nullptr);
  ::hs_core::FwCheck c = ::hs_core::fw_check_offer(json, this->model_, kFwVariant, slot != nullptr ? slot->size : 0);
  if (c.offer.id.empty())
    return;
  if (c.ok) {
    const std::string state = this->fw_state_();
    if (this->fw_active_ || this->fw_restart_at_ > 0.0)
      c.error = "an update is already under way";
    else if (state.find("\"ota\":\"pending\"") != std::string::npos)
      c.error = "the running image isn't confirmed yet";
    else if (this->sat_.turn_open() || this->sat_.ringing(now))
      c.error = "busy (a voice turn or a ringing timer)";
    else if (c.offer.build <= fw_build_floor(HOMESPEAK_FW_BUILD))
      c.error = "an older (or the same) release than the last one written";
    else if (!this->address_.has_value() || this->token_.empty())
      c.error = "no server address or token";
    c.ok = c.error.empty();
  }
  if (!c.ok) {
    ESP_LOGW(TAG, "Firmware update refused: %s", c.error.c_str());
    this->send_text(::hs_core::fw_result_json(c.offer.id, false, c.error));
    return;
  }
  const auto &a = *this->address_;
  const std::string host = a.host.find(':') != std::string::npos ? "[" + a.host + "]" : a.host;
  this->fw_offer_ = c.offer;
  this->fw_active_ = true;
  this->fw_cancel_ = false;
  this->fw_pct_ = 0;
  this->fw_pct_sent_ = 0;
  ESP_LOGI(TAG, "Firmware %s offered (%u bytes); downloading", c.offer.version.c_str(),
           static_cast<unsigned>(c.offer.size));
  this->send_text(::hs_core::fw_progress_json(c.offer.id, 0));
  Job j{Job::FIRMWARE, c.offer.id, "https://" + host + ":" + std::to_string(a.port) + c.offer.path, ""};
  j.auth = "Bearer " + this->token_;
  this->post_job_(std::move(j));
}

void HomespeakComponent::firmware_loop_(double now) {
  if (this->fw_restart_at_ > 0.0 && now >= this->fw_restart_at_) {
    // Selected and about to boot: still never in the middle of a turn or a ringing timer. Wait for it to end.
    if (this->sat_.turn_open() || this->sat_.ringing(now)) {
      this->fw_restart_at_ = now + 1.0;
    } else {
      this->link_.close();
      App.safe_reboot();
    }
  }
  if (this->fw_active_) {
    // Never during a voice turn or a ringing timer; and a link that dropped can't hear the result.
    if (this->sat_.turn_open() || this->sat_.ringing(now) || this->phase_ != Phase::CONNECTED)
      this->fw_cancel_ = true;
    const int pct = this->fw_pct_.load();
    if (pct / 10 != this->fw_pct_sent_ / 10 && pct < 100) {
      this->fw_pct_sent_ = pct;
      this->send_text(::hs_core::fw_progress_json(this->fw_offer_.id, pct));
    }
  }
  if (this->fw_on_trial_) {
    if (this->phase_ == Phase::CONNECTED) {
      if (this->fw_healthy_since_ < 0.0)
        this->fw_healthy_since_ = now;
    } else {
      this->fw_healthy_since_ = -1.0;
    }
    if (this->fw_healthy_since_ >= 0.0 && now - this->fw_healthy_since_ >= kFwStableS) {
      const esp_err_t err = esp_ota_mark_app_valid_cancel_rollback();
      ESP_LOGI(TAG, "New firmware confirmed after %.0f s connected (%s)", kFwStableS, esp_err_to_name(err));
      this->fw_on_trial_ = false;
      this->fw_state_due_ = 0.0;  // tell Homespeak now
    } else if (now >= kFwDeadlineS) {
      ESP_LOGE(TAG, "New firmware not healthy within %.0f s: rolling back", kFwDeadlineS);
      this->link_.close();
      esp_ota_mark_app_invalid_rollback_and_reboot();  // returns only if there is nothing to go back to
      this->fw_on_trial_ = false;
    }
  }
  // fw.state after the hello, and again when it changes (safe_mode confirms a new image after a minute).
  if (this->phase_ == Phase::CONNECTED && now >= this->fw_state_due_) {
    this->fw_state_due_ = now + 5.0;
    const std::string st = this->fw_state_();
    if (st != this->fw_state_sent_ && this->send_text(st))
      this->fw_state_sent_ = st;
  }
}

// The worker: the image from Homespeak over the same pinned TLS as the link, with the device's own token, straight
// into the other OTA slot. Checked against the signed sha256 before it is made bootable.
HomespeakComponent::Result HomespeakComponent::run_firmware_(const Job &j) {
  Result r;
  r.type = j.type;
  r.id = j.id;
  const ::hs_core::FwOffer &o = this->fw_offer_;
  const esp_partition_t *part = esp_ota_get_next_update_partition(nullptr);
  if (part == nullptr) {
    r.error = "no OTA slot";
    return r;
  }
  esp_http_client_config_t cfg{};
  cfg.url = j.url.c_str();
  cfg.crt_bundle_attach = pin_tls_attach;
  cfg.skip_cert_common_name_check = true;
  cfg.timeout_ms = 20000;
  cfg.buffer_size = 4096;
  esp_http_client_handle_t c = esp_http_client_init(&cfg);
  if (c == nullptr) {
    r.error = "no memory for the download";
    return r;
  }
  esp_http_client_set_header(c, "Authorization", j.auth.c_str());
  esp_ota_handle_t ota = 0;
  bool begun = false;
  // Internal RAM: a flash write from PSRAM goes through a tiny bounce buffer.
  auto *buf = static_cast<uint8_t *>(heap_caps_malloc(4096, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
  if (buf == nullptr) {
    r.error = "no memory for the download";
  } else if (esp_http_client_open(c, 0) != ESP_OK) {
    this->log_rejected_certificate_();
    r.error = "can't reach Homespeak for the image";
  } else {
    const int64_t len = esp_http_client_fetch_headers(c);
    const int status = esp_http_client_get_status_code(c);
    if (status != 200 || len != static_cast<int64_t>(o.size)) {
      char why[64];
      std::snprintf(why, sizeof(why), "image request refused: HTTP %d, %lld bytes", status, static_cast<long long>(len));
      r.error = why;
    } else if (esp_ota_begin(part, o.size, &ota) != ESP_OK) {
      r.error = "can't start writing the OTA slot";
    } else {
      begun = true;
      ::hs_core::Sha256 sha;
      uint32_t got = 0;
      while (got < o.size) {
        if (this->fw_cancel_.load()) {
          r.error = "cancelled";
          break;
        }
        const int n = esp_http_client_read(c, reinterpret_cast<char *>(buf),
                                           static_cast<int>(std::min<uint32_t>(4096, o.size - got)));
        if (n <= 0) {
          r.error = "the image download was cut off";
          break;
        }
        sha.update(buf, n);
        if (esp_ota_write(ota, buf, n) != ESP_OK) {
          r.error = "flash write failed";
          break;
        }
        got += n;
        this->fw_pct_ = static_cast<int>(static_cast<uint64_t>(got) * 100 / o.size);
      }
      if (r.error.empty()) {
        uint8_t d[32];
        sha.finish(d);
        if (std::memcmp(d, o.sha256, 32) != 0)
          r.error = "the image's sha256 isn't the signed one";
      }
      // A cancel can land while the last chunk is read or written: look again before anything is made bootable.
      if (r.error.empty() && this->fw_cancel_.load())
        r.error = "cancelled";
      if (r.error.empty()) {
        begun = false;  // esp_ota_end frees the handle either way
        if (esp_ota_end(ota) != ESP_OK)
          r.error = "the written image doesn't check out";
        else if (this->fw_cancel_.load())
          r.error = "cancelled";  // written but never selected: it doesn't boot
      }
      if (r.error.empty()) {
        // Past the last cancel: the floor goes up and the version on trial is noted, then the image is selected.
        nvs_handle_t h;
        if (nvs_open(kFwNvs, NVS_READWRITE, &h) != ESP_OK) {
          r.error = "can't record the update in NVS";
        } else {
          if (nvs_set_u32(h, "floor", o.build) != ESP_OK || nvs_set_str(h, "trying", o.version.c_str()) != ESP_OK ||
              nvs_commit(h) != ESP_OK)
            r.error = "can't record the update in NVS";
          nvs_close(h);
        }
      }
      if (r.error.empty() && esp_ota_set_boot_partition(part) != ESP_OK)
        r.error = "can't select the new image";
    }
  }
  if (begun)
    esp_ota_abort(ota);
  if (buf != nullptr)
    heap_caps_free(buf);
  esp_http_client_cleanup(c);
  r.ok = r.error.empty();
  return r;
}

}  // namespace esphome::homespeak
