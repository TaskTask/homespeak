// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "ws_link.h"

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <set>

#include <esp_heap_caps.h>
#include <freertos/FreeRTOS.h>
#include <freertos/idf_additions.h>
#include <freertos/queue.h>
#include <freertos/task.h>
#include <mbedtls/ssl.h>
#include <mbedtls/x509_crt.h>
#include <sdkconfig.h>

#include "pairing.h"
#include "sha256.h"
#include "esphome/core/log.h"

namespace esphome::homespeak {

static const char *const TAG = "homespeak.link";
// Queued events, each up to a speaker frame or a JSON message, in internal RAM: about 2 s of reply audio.
static constexpr size_t kMaxEvents = 96;

// ----------------------------------------------------------------------------------------------------- the pin
static std::mutex s_pin_lock;
static std::string s_pin;
static std::string s_rejected;
static mbedtls_x509_crt s_no_ca;  // an empty trust anchor list: the pin decides, as esp_crt_bundle does with its own
static bool s_no_ca_ready = false;

void set_tls_pin(const std::string &pin) {
  std::lock_guard<std::mutex> g(s_pin_lock);
  s_pin = pin;
}

std::string take_rejected_certificate() {
  std::lock_guard<std::mutex> g(s_pin_lock);
  std::string out;
  out.swap(s_rejected);
  return out;
}

// mbedTLS calls this for each certificate in the server's chain, the server's own last (depth 0). Only that one is
// judged, by the SHA-256 of its DER bytes; the handshake itself proves the server holds its key.
static int pin_verify(void * /*ctx*/, mbedtls_x509_crt *crt, int depth, uint32_t *flags) {
  if (depth > 0) {
    *flags = 0;
    return 0;
  }
  const std::string got = ::hs_core::sha256_hex(crt->raw.p, crt->raw.len);
  std::lock_guard<std::mutex> g(s_pin_lock);
  if (s_pin.size() == 64 && ::hs_core::pin_matches(got, s_pin)) {
    *flags = 0;
  } else {
    s_rejected = got;
    *flags |= MBEDTLS_X509_BADCERT_NOT_TRUSTED;
  }
  return 0;
}

esp_err_t pin_tls_attach(void *ssl_conf) {
  auto *conf = static_cast<mbedtls_ssl_config *>(ssl_conf);
  if (!s_no_ca_ready) {
    mbedtls_x509_crt_init(&s_no_ca);
    s_no_ca_ready = true;
  }
  mbedtls_ssl_conf_ca_chain(conf, &s_no_ca, nullptr);
  mbedtls_ssl_conf_authmode(conf, MBEDTLS_SSL_VERIFY_REQUIRED);
  mbedtls_ssl_conf_verify(conf, pin_verify, nullptr);
  return ESP_OK;
}

// -------------------------------------------------------------------------------------------------- the teardown
// Old clients are closed and freed here, one at a time, off ESPHome's loop. The task is made at the first close
// and stays (3 KB of stack); a client that can't be queued is freed on the caller as before.
static QueueHandle_t s_reap_queue = nullptr;
static std::atomic<int> s_reaping{0};
// The clients a sender task is sending on right now. A client is closed and freed only once no sender is on it:
// close() takes it from the sender first (tx_client_), and the teardown waits here for the send in flight (at most
// WsLink::kSendTimeoutMs, unless the send is stuck: then the teardown is abandoned, abandon_closing).
static std::mutex s_busy_lock;
static std::multiset<esp_websocket_client_handle_t> s_busy;
// Bumped by abandon_closing: a sender of an older generation is stuck too, so the next open() starts a new one and
// the old one stops for good once its send returns.
static std::atomic<uint32_t> s_sender_gen{0};

static void set_busy(esp_websocket_client_handle_t c, bool on) {
  std::lock_guard<std::mutex> g(s_busy_lock);
  if (on) {
    s_busy.insert(c);
  } else {
    auto it = s_busy.find(c);
    if (it != s_busy.end())
      s_busy.erase(it);
  }
}

static void wait_sender_off(esp_websocket_client_handle_t c) {
  for (;;) {
    {
      std::lock_guard<std::mutex> g(s_busy_lock);
      if (s_busy.count(c) == 0)
        return;
    }
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

static void reap_task(void *arg) {
  auto q = static_cast<QueueHandle_t>(arg);  // its own queue, given at creation: never the global before it is set
  for (;;) {
    esp_websocket_client_handle_t c = nullptr;
    if (xQueueReceive(q, &c, portMAX_DELAY) != pdTRUE || c == nullptr)
      continue;
    wait_sender_off(c);
    if (esp_websocket_client_is_connected(c))
      esp_websocket_client_close(c, pdMS_TO_TICKS(1000));
    esp_websocket_client_destroy(c);  // waits for the client's task to stop: fine here
    int n = s_reaping.load();
    while (n > 0 && !s_reaping.compare_exchange_weak(n, n - 1)) {
    }
  }
}

static bool reap_later(esp_websocket_client_handle_t c) {
  if (s_reap_queue == nullptr) {
    QueueHandle_t q = xQueueCreate(4, sizeof(esp_websocket_client_handle_t));
    if (q == nullptr)
      return false;
    if (xTaskCreate(reap_task, "hs_ws_reap", 3072, q, 4, nullptr) != pdPASS) {
      vQueueDelete(q);
      return false;
    }
    s_reap_queue = q;
  }
  s_reaping.fetch_add(1);
  if (xQueueSend(s_reap_queue, &c, 0) != pdTRUE) {
    s_reaping.fetch_sub(1);
    return false;
  }
  return true;
}

bool WsLink::closing() { return s_reaping.load() > 0; }

void WsLink::abandon_closing() {
  // The stuck task keeps its queue; the next close makes a new task and queue. A client it frees later only
  // lowers the count, which is floored at 0 here.
  s_reap_queue = nullptr;
  s_reaping.store(0);
  s_sender_gen.fetch_add(1);  // its client's sender may be stuck in the same send: the next open() starts another
}

// ------------------------------------------------------------------------------------------------------ the link
bool WsLink::open(const std::string &uri, const std::string &headers) {
  this->close();
  if (closing()) {
    ESP_LOGD(TAG, "the last link is still closing: not opening yet");
    return false;
  }
  this->uri_ = uri;
  this->headers_ = headers;
  esp_websocket_client_config_t cfg{};
  cfg.uri = this->uri_.c_str();
  cfg.headers = this->headers_.empty() ? nullptr : this->headers_.c_str();
  cfg.crt_bundle_attach = pin_tls_attach;
  cfg.skip_cert_common_name_check = true;  // the pin is stricter than a name check
  cfg.disable_auto_reconnect = true;       // the component decides when to try again
  cfg.buffer_size = 2048;
  cfg.task_stack = 8192;
  cfg.task_prio = 5;
  cfg.network_timeout_ms = 10000;
  cfg.ping_interval_sec = 10;
  cfg.pingpong_timeout_sec = 30;
  this->client_ = esp_websocket_client_init(&cfg);
  if (this->client_ == nullptr) {
    ESP_LOGE(TAG, "can't make a WebSocket client");
    return false;
  }
  {
    std::lock_guard<std::mutex> g(this->lock_);
    this->current_ = this->client_;
  }
  esp_websocket_register_events(this->client_, WEBSOCKET_EVENT_ANY, &WsLink::handler_, this);
  if (esp_websocket_client_start(this->client_) != ESP_OK) {
    ESP_LOGE(TAG, "can't start the WebSocket client");
    this->close();
    return false;
  }
  if (!this->direct_ && !this->start_sender_()) {
    ESP_LOGW(TAG, "no task for sending: sends wait on the main loop, as before");
    this->direct_ = true;
  }
  {
    std::lock_guard<std::mutex> g(this->out_lock_);
    this->out_.clear();
    this->out_bytes_ = 0;
    this->tx_client_ = this->client_;
  }
  return true;
}

// The sender: one task for the device's life, its stack in PSRAM where there is some (it only sends: no flash
// access), else in internal RAM.
bool WsLink::start_sender_() {
  const uint32_t gen = s_sender_gen.load();
  if (this->sender_task_ != nullptr && this->sender_gen_ == gen)
    return true;
  this->sender_gen_ = gen;  // read by the new task as its own
  this->sender_task_ = nullptr;
#if CONFIG_SPIRAM_ALLOW_STACK_EXTERNAL_MEMORY
  if (xTaskCreatePinnedToCoreWithCaps(&WsLink::sender_, "hs_ws_tx", 6144, this, 5, &this->sender_task_,
                                      tskNO_AFFINITY, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT) == pdPASS)
    return true;
  this->sender_task_ = nullptr;
#endif
  return xTaskCreate(&WsLink::sender_, "hs_ws_tx", 6144, this, 5, &this->sender_task_) == pdPASS;
}

void WsLink::sender_(void *arg) {
  auto *self = static_cast<WsLink *>(arg);
  const uint32_t mine = self->sender_gen_;
  for (;;) {
    ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
    for (;;) {
      if (mine != s_sender_gen.load()) {
        // given up (it was stuck): a newer sender has the queue. This one stops for good; its stack is lost, as
        // the abandoned teardown's clients are.
        for (;;)
          vTaskSuspend(nullptr);
      }
      Out o;
      esp_websocket_client_handle_t c = nullptr;
      {
        std::lock_guard<std::mutex> g(self->out_lock_);
        if (mine != s_sender_gen.load() || self->out_.empty() || self->tx_client_ == nullptr)
          break;
        o = std::move(self->out_.front());
        self->out_.pop_front();
        self->out_bytes_ -= std::min(self->out_bytes_, o.len);
        c = self->tx_client_;
        set_busy(c, true);  // under out_lock_: close() can't take the client between the read and this
      }
      if (esp_websocket_client_is_connected(c)) {
        const auto n = static_cast<int>(o.len);
        const TickType_t t = pdMS_TO_TICKS(kSendTimeoutMs);
        if (o.binary)
          esp_websocket_client_send_bin(c, o.data.get(), n, t);
        else
          esp_websocket_client_send_text(c, o.data.get(), n, t);
      }
      set_busy(c, false);
    }
  }
}

void WsLink::Free::operator()(char *p) const { heap_caps_free(p); }

size_t WsLink::room() {
  if (this->direct_)
    return SIZE_MAX;
  std::lock_guard<std::mutex> g(this->out_lock_);
  return this->out_bytes_ >= kMaxOutBytes ? 0 : kMaxOutBytes - this->out_bytes_;
}

bool WsLink::queue_(bool binary, const char *data, size_t len) {
  {
    std::lock_guard<std::mutex> g(this->out_lock_);
    if (this->tx_client_ == nullptr)
      return false;
    const size_t cap = binary ? kMaxOutBytes : 2 * kMaxOutBytes;  // text may use the audio's room as well
    // full: the oldest mic audio goes first (a stall loses audio, not the link or a control message)
    for (auto it = this->out_.begin(); this->out_bytes_ + len > cap && it != this->out_.end();) {
      if (it->binary) {
        this->out_bytes_ -= std::min(this->out_bytes_, it->len);
        it = this->out_.erase(it);
        this->dropped_.fetch_add(1);
      } else {
        ++it;
      }
    }
    if (this->out_bytes_ + len > cap) {
      if (binary)
        this->dropped_.fetch_add(1);
      return false;
    }
    auto *p = static_cast<char *>(heap_caps_malloc(len > 0 ? len : 1, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    if (p == nullptr)
      p = static_cast<char *>(heap_caps_malloc(len > 0 ? len : 1, MALLOC_CAP_8BIT));
    if (p == nullptr) {
      if (binary)
        this->dropped_.fetch_add(1);
      return false;
    }
    if (len > 0)
      std::memcpy(p, data, len);
    this->out_.push_back(Out{binary, std::unique_ptr<char, Free>(p), len});
    this->out_bytes_ += len;
  }
  xTaskNotifyGive(this->sender_task_);
  return true;
}

void WsLink::close() {
  if (this->client_ == nullptr)
    return;
  esp_websocket_client_handle_t c = this->client_;
  this->client_ = nullptr;
  {
    // from here its events are dropped: handler_ checks current_ under the same lock it reads the buffers with
    std::lock_guard<std::mutex> g(this->lock_);
    this->current_ = nullptr;
    this->events_.clear();
    this->partial_.clear();
    this->last_error_.clear();  // a reason is this client's only
  }
  {
    // the sender lets go of it (a send in flight finishes first, on the teardown task)
    std::lock_guard<std::mutex> g(this->out_lock_);
    this->tx_client_ = nullptr;
    this->out_.clear();
    this->out_bytes_ = 0;
  }
  if (!reap_later(c)) {
    wait_sender_off(c);
    if (esp_websocket_client_is_connected(c))
      esp_websocket_client_close(c, pdMS_TO_TICKS(1000));
    esp_websocket_client_destroy(c);
  }
}

bool WsLink::connected() const { return this->client_ != nullptr && esp_websocket_client_is_connected(this->client_); }

bool WsLink::send_text(const std::string &text) {
  if (!this->connected())
    return false;
  if (this->direct_)
    return esp_websocket_client_send_text(this->client_, text.data(), static_cast<int>(text.size()),
                                          pdMS_TO_TICKS(200)) == static_cast<int>(text.size());
  return this->queue_(false, text.data(), text.size());
}

bool WsLink::send_binary(const uint8_t *data, size_t len) {
  if (!this->connected())
    return false;
  if (this->direct_)
    return esp_websocket_client_send_bin(this->client_, reinterpret_cast<const char *>(data), static_cast<int>(len),
                                         pdMS_TO_TICKS(50)) == static_cast<int>(len);
  return this->queue_(true, reinterpret_cast<const char *>(data), len);
}

// The client's ERROR text, short: what failed and the errno ("esp_transport_write() returned 0, errno=11").
static std::string short_error(const std::string &msg) {
  std::string out = msg.substr(0, msg.find(','));
  const size_t e = msg.find("errno=");
  if (e != std::string::npos && out.find("errno=") == std::string::npos)
    out += ", " + msg.substr(e, msg.find_first_of(", ", e) - e);
  return out.substr(0, 72);
}

// Why the client dropped the link, in a few words for diag.drop (1.13): its error type, the socket's errno and
// the TLS stack's error, and the text of the ERROR before it (which says whether a write or a read failed).
static std::string drop_reason(int32_t id, const esp_websocket_event_data_t *d, const std::string &error) {
  char buf[64];
  const auto &e = d->error_handle;
  switch (e.error_type) {
    case WEBSOCKET_ERROR_TYPE_TCP_TRANSPORT:
      std::snprintf(buf, sizeof(buf), "transport errno %d tls 0x%x/-0x%x", e.esp_transport_sock_errno,
                    static_cast<unsigned>(e.esp_tls_last_esp_err), static_cast<unsigned>(-e.esp_tls_stack_err));
      break;
    case WEBSOCKET_ERROR_TYPE_PONG_TIMEOUT:
      std::snprintf(buf, sizeof(buf), "no pong");
      break;
    case WEBSOCKET_ERROR_TYPE_HANDSHAKE:
      std::snprintf(buf, sizeof(buf), "handshake %d", e.esp_ws_handshake_status_code);
      break;
    case WEBSOCKET_ERROR_TYPE_SERVER_CLOSE:
      std::snprintf(buf, sizeof(buf), "server close");
      break;
    default:
      std::snprintf(buf, sizeof(buf), "%s",
                    id == WEBSOCKET_EVENT_CLOSED ? "closed" : id == WEBSOCKET_EVENT_ERROR ? "error" : "disconnected");
      break;
  }
  std::string out = buf;
  if (!error.empty())
    out += ": " + error;
  return out.substr(0, 96);
}

bool WsLink::pop(Event &out) {
  std::lock_guard<std::mutex> g(this->lock_);
  if (this->events_.empty())
    return false;
  out = std::move(this->events_.front());
  this->events_.pop_front();
  return true;
}

void WsLink::push_locked_(Event e) {
  if (this->events_.size() >= kMaxEvents) {
    // the main loop fell behind: keep control messages, drop the oldest audio
    for (auto it = this->events_.begin(); it != this->events_.end(); ++it) {
      if (it->type == Event::BINARY) {
        this->events_.erase(it);
        break;
      }
    }
    if (this->events_.size() >= kMaxEvents)
      this->events_.pop_front();
  }
  this->events_.push_back(std::move(e));
}

void WsLink::handler_(void *arg, esp_event_base_t /*base*/, int32_t id, void *event_data) {
  auto *self = static_cast<WsLink *>(arg);
  auto *d = static_cast<esp_websocket_event_data_t *>(event_data);
  // the buffers and the queue are read under lock_, and so is current_: a closed client's last events (it is being
  // torn down on another task) are not this link's, and can't touch what a new client is filling
  std::lock_guard<std::mutex> g(self->lock_);
  if (d == nullptr || d->client == nullptr || d->client != self->current_)
    return;
  switch (id) {
    case WEBSOCKET_EVENT_CONNECTED:
      self->push_locked_(Event{Event::CONNECTED, {}, 0});
      break;
    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED:
      self->push_locked_(Event{Event::DISCONNECTED, drop_reason(id, d, self->last_error_), 0});
      self->last_error_.clear();
      break;
    case WEBSOCKET_EVENT_ERROR:
      // the text says what failed ("esp_transport_write() returned 0, ... errno=11"): it is the reason given
      if (d->data_ptr != nullptr && d->data_len > 0)
        self->last_error_ = short_error(std::string(d->data_ptr, static_cast<size_t>(d->data_len)));
      if (d->error_handle.esp_ws_handshake_status_code != 0)
        self->push_locked_(Event{Event::HTTP_STATUS, {}, d->error_handle.esp_ws_handshake_status_code});
      self->push_locked_(Event{Event::DISCONNECTED, drop_reason(id, d, self->last_error_), 0});
      break;
    case WEBSOCKET_EVENT_DATA: {
      if (d == nullptr)
        break;
      if (d->op_code == 0x08) {  // close: a 2-byte code, then the reason
        int code = 0;
        if (d->data_len >= 2)
          code = (static_cast<uint8_t>(d->data_ptr[0]) << 8) | static_cast<uint8_t>(d->data_ptr[1]);
        std::string reason;
        if (d->data_len > 2)
          reason.assign(d->data_ptr + 2, d->data_len - 2);
        self->push_locked_(Event{Event::CLOSED_BY_SERVER, reason, code});
        break;
      }
      if (d->op_code != 0x01 && d->op_code != 0x02 && d->op_code != 0x00)
        break;  // ping and pong are the client's
      if (d->payload_offset == 0) {
        self->partial_.clear();
        if (d->op_code != 0x00)
          self->partial_op_ = d->op_code;
      }
      if (d->payload_len > 64 * 1024)
        break;  // nothing Homespeak sends is this big
      self->partial_.append(d->data_ptr, d->data_len);
      if (d->payload_offset + d->data_len >= d->payload_len) {
        self->push_locked_(Event{self->partial_op_ == 0x02 ? Event::BINARY : Event::TEXT, std::move(self->partial_), 0});
        self->partial_.clear();
      }
      break;
    }
    default:
      break;
  }
}

}  // namespace esphome::homespeak
