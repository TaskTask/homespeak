// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// One WebSocket link to Homespeak over wss://, with the server's certificate pinned in the TLS handshake (the pin is
// built into the firmware): esp_websocket_client on esp-tls, and the TLS stack's verify callback compares the
// SHA-256 of the certificate the server presents with the pin before anything (the token included) is sent.
//
// esp_websocket_client runs its own task; its events are queued here and read from ESPHome's main loop with pop().
#include <deque>
#include <mutex>
#include <string>

#include <esp_websocket_client.h>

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
  bool send_text(const std::string &text, uint32_t timeout_ms = 200);
  bool send_binary(const uint8_t *data, size_t len, uint32_t timeout_ms = 50);
  bool pop(Event &out);

 protected:
  static void handler_(void *arg, esp_event_base_t base, int32_t id, void *data);
  void push_locked_(Event e);  // lock_ held

  esp_websocket_client_handle_t client_ = nullptr;
  esp_websocket_client_handle_t current_ = nullptr;  // whose events count (lock_; read on the client's task)
  std::string uri_, headers_;
  std::mutex lock_;
  std::deque<Event> events_;
  std::string partial_;
  int partial_op_ = 0;
};

}  // namespace esphome::homespeak
