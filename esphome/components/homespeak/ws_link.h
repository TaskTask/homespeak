// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// One WebSocket link to Homespeak over wss://, with the server's certificate pinned in the TLS handshake (the pin is
// built into the firmware): esp_websocket_client on esp-tls, and the TLS stack's verify callback compares the
// SHA-256 of the certificate the server presents with the pin before anything (the token included) is sent.
//
// esp_websocket_client runs its own task; its events are queued here and read from ESPHome's main loop with pop().
// What goes out is queued too, and a task of its own sends it: esp_websocket_client drops the whole link when
// a send can't get room on the socket within its timeout, and the main loop's 50 ms (mic audio) and 200 ms (text)
// were short enough for a busy Wi-Fi link, music streaming in, to end it (the Satellite1, Dec 25 2026).
#include <atomic>
#include <deque>
#include <memory>
#include <mutex>
#include <string>

#include <esp_websocket_client.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

namespace esphome::homespeak {

// The pin every TLS connection made through pin_tls_attach is checked against (64 hex digits), and the SHA-256 of
// the last certificate that didn't match, for the log (taking it clears it).
void set_tls_pin(const std::string &pin);
std::string take_rejected_certificate();
// For esp-tls's crt_bundle_attach: verify the server by the pin instead of a CA bundle.
esp_err_t pin_tls_attach(void *ssl_conf);

class WsLink {
 public:
  struct Event {
    enum Type { CONNECTED, DISCONNECTED, TEXT, BINARY, CLOSED_BY_SERVER, HTTP_STATUS } type;
    std::string data;
    int code = 0;  // CLOSED_BY_SERVER: the close code; HTTP_STATUS: the upgrade's HTTP status
  };

  ~WsLink() { this->close(); }
  // Opens wss://... with extra request headers ("Authorization: Bearer ...\r\n"). Connects in the background.
  bool open(const std::string &uri, const std::string &headers);
  // Closes the link and frees the client. The teardown runs on a task of its own, never on the caller's: freeing a
  // client waits for its task to stop, and that task can sit in a TLS read or write for seconds when the network
  // stalls, which held ESPHome's loop past the task watchdog (#137). Events from the old client are dropped.
  // Never call it from the client's own task (pop() hands events to the main loop).
  void close();
  // An old client is still being torn down: open() waits for it, so two TLS sessions never hold memory at once.
  static bool closing();
  // Last resort (#166): the teardown task has been stuck past Reconnect::kReapStuckS. Its clients are given up (their
  // memory is lost) and a new teardown task takes the next ones, so the link can be opened again.
  static void abandon_closing();
  bool is_open() const { return this->client_ != nullptr; }
  bool connected() const;
  // Queued for the sender task; false: not connected, or the queue is full (mic audio over kMaxOutBytes drops the
  // oldest audio first; text is never dropped for audio).
  bool send_text(const std::string &text);
  bool send_binary(const uint8_t *data, size_t len);
  bool pop(Event &out);
  // Bytes the queue can take now for mic audio.
  size_t room();
  // Mic audio dropped because the queue was full, since boot.
  uint32_t dropped() const { return this->dropped_.load(); }
  // About 0.6 s of mic audio, or a few JSON messages: a stall longer than that loses audio, not the link.
  static constexpr size_t kMaxOutBytes = 24 * 1024;
  // How long one send may wait for room on the socket before esp_websocket_client gives the link up: a link that
  // can't take a frame in this long is dead.
  static constexpr uint32_t kSendTimeoutMs = 3000;

 protected:
  static void handler_(void *arg, esp_event_base_t base, int32_t id, void *data);
  static void sender_(void *arg);
  void push_locked_(Event e);  // lock_ held
  bool queue_(bool binary, const char *data, size_t len);
  bool start_sender_();

  esp_websocket_client_handle_t client_ = nullptr;
  esp_websocket_client_handle_t current_ = nullptr;  // whose events count (lock_; read on the client's task)
  std::string uri_, headers_;
  std::mutex lock_;
  std::deque<Event> events_;
  std::string partial_;
  int partial_op_ = 0;
  std::string last_error_;  // lock_: the client's last ERROR text, the reason for the DISCONNECTED after it

  // A queued message: its bytes in PSRAM where there is some (internal RAM is what runs short), freed once sent.
  struct Free {
    void operator()(char *p) const;
  };
  struct Out {
    bool binary = false;
    std::unique_ptr<char, Free> data;
    size_t len = 0;
  };
  std::mutex out_lock_;
  std::deque<Out> out_;      // out_lock_
  size_t out_bytes_ = 0;     // out_lock_
  esp_websocket_client_handle_t tx_client_ = nullptr;  // out_lock_: the client the sender may use
  TaskHandle_t sender_task_ = nullptr;
  uint32_t sender_gen_ = 0;  // the generation of sender_task_ (s_sender_gen when it was made)
  bool direct_ = false;      // no sender task could be made: send on the caller, as before
  std::atomic<uint32_t> dropped_{0};
};

}  // namespace esphome::homespeak
