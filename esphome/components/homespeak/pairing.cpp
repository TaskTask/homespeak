// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "pairing.h"

#include <ArduinoJson.h>

namespace hs_core {

namespace {
bool is_hex(char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'); }
char lower(char c) { return (c >= 'A' && c <= 'Z') ? static_cast<char>(c - 'A' + 'a') : c; }
}  // namespace

std::string to_hex(const uint8_t *data, size_t len) {
  static const char *kHex = "0123456789abcdef";
  std::string s;
  s.reserve(len * 2);
  for (size_t i = 0; i < len; i++) {
    s.push_back(kHex[data[i] >> 4]);
    s.push_back(kHex[data[i] & 0x0F]);
  }
  return s;
}

std::string device_id_from_mac(std::string_view prefix, const uint8_t mac[6]) {
  std::string s(prefix);
  s += to_hex(mac + 3, 3);
  return s;
}

std::optional<std::string> normalize_pin(std::string_view pin) {
  std::string out;
  for (char c : pin) {
    if (c == ':' || c == ' ')
      continue;
    if (!is_hex(c))
      return std::nullopt;
    out.push_back(lower(c));
  }
  if (out.size() != 16 && out.size() != 64)
    return std::nullopt;
  return out;
}

bool pin_matches(std::string_view sha256_hex, std::string_view want) {
  if (sha256_hex.size() != 64)
    return false;
  auto w = normalize_pin(want);
  if (!w)
    return false;
  return sha256_hex.substr(0, w->size()) == *w;
}

std::string short_pin_display(std::string_view pin) {
  auto p = normalize_pin(pin);
  if (!p)
    return "";
  std::string s;
  for (size_t i = 0; i < 16; i++) {
    if (i > 0 && i % 4 == 0)
      s.push_back(' ');
    s.push_back((*p)[i]);
  }
  return s;
}

bool advert_matches(std::string_view v, std::string_view pin16, std::string_view built_in_pin) {
  if (v != "1")
    return false;
  auto a = normalize_pin(pin16);
  auto b = normalize_pin(built_in_pin);
  if (!a || !b || a->size() != 16 || b->size() != 64)
    return false;
  return b->substr(0, 16) == *a;
}

std::optional<ServerAddress> parse_server_url(std::string_view url) {
  constexpr std::string_view kScheme = "wss://";
  if (url.substr(0, kScheme.size()) != kScheme)
    return std::nullopt;
  std::string_view rest = url.substr(kScheme.size());
  while (!rest.empty() && rest.back() == '/')
    rest.remove_suffix(1);
  if (rest.empty() || rest.find('/') != std::string_view::npos || rest.find('@') != std::string_view::npos)
    return std::nullopt;
  ServerAddress a;
  std::string_view host = rest, port;
  if (rest.front() == '[') {
    const size_t close = rest.find(']');
    if (close == std::string_view::npos)
      return std::nullopt;
    host = rest.substr(1, close - 1);
    std::string_view after = rest.substr(close + 1);
    if (!after.empty()) {
      if (after.front() != ':')
        return std::nullopt;
      port = after.substr(1);
    }
  } else {
    const size_t colon = rest.rfind(':');
    if (colon != std::string_view::npos) {
      host = rest.substr(0, colon);
      port = rest.substr(colon + 1);
      if (host.find(':') != std::string_view::npos)
        return std::nullopt;  // an IPv6 literal needs brackets
    }
  }
  if (host.empty())
    return std::nullopt;
  a.host = std::string(host);
  if (!port.empty()) {
    uint32_t p = 0;
    for (char c : port) {
      if (c < '0' || c > '9')
        return std::nullopt;
      p = p * 10 + static_cast<uint32_t>(c - '0');
      if (p > 65535)
        return std::nullopt;
    }
    if (p == 0)
      return std::nullopt;
    a.port = static_cast<uint16_t>(p);
  }
  return a;
}

std::string server_url(const ServerAddress &a) {
  const bool v6 = a.host.find(':') != std::string::npos;
  return std::string("wss://") + (v6 ? "[" : "") + a.host + (v6 ? "]" : "") + ":" + std::to_string(a.port);
}

std::string pair_hello(std::string_view hw, std::string_view fw, std::string_view model) {
  JsonDocument doc;
  doc["t"] = "hello";
  JsonObject proto = doc["proto"].to<JsonObject>();
  proto["major"] = kProtoMajor;
  proto["minor"] = kProtoMinor;
  doc["hw"] = std::string(hw);
  doc["kind"] = "voice";
  doc["fw"] = std::string(fw);
  doc["name"] = std::string(hw);
  doc["model"] = std::string(model);
  std::string out;
  serializeJson(doc, out);
  return out;
}

namespace {
std::string str(JsonVariantConst v) {
  const char *s = v.as<const char *>();
  return s != nullptr ? std::string(s) : std::string();
}
bool all_digits(std::string_view s) {
  for (char c : s)
    if (c < '0' || c > '9')
      return false;
  return !s.empty();
}
}  // namespace

PairMessage parse_pair_message(std::string_view json) {
  PairMessage m;
  JsonDocument doc;
  if (deserializeJson(doc, json.data(), json.size()) != DeserializationError::Ok || !doc.is<JsonObject>())
    return m;
  const std::string t = str(doc["t"]);
  if (t == "pair.code") {
    const std::string code = str(doc["code"]);
    if (code.size() != 6 || !all_digits(code))
      return m;
    auto pin = normalize_pin(str(doc["pin"]));
    m.code = code;
    m.pin = pin ? *pin : "";
    m.expires_s = doc["expires_in"].is<uint32_t>() ? doc["expires_in"].as<uint32_t>() : 600;
    m.kind = PairMessage::Kind::Code;
  } else if (t == "pair.ok") {
    m.token = str(doc["token"]);
    if (!token_ok(m.token))
      return PairMessage{};
    auto pin = normalize_pin(str(doc["pin"]));
    m.pin = pin ? *pin : "";
    m.device = str(doc["device"]);
    m.voice = str(doc["voice"]);
    m.kind = PairMessage::Kind::Ok;
  } else if (t == "ping") {
    m.kind = PairMessage::Kind::Ping;
  } else if (t == "pair.rejected") {
    m.kind = PairMessage::Kind::Rejected;
  } else if (t == "pair.expired") {
    m.kind = PairMessage::Kind::Expired;
  } else if (t == "pair.refused") {
    m.reason = str(doc["reason"]);
    m.kind = PairMessage::Kind::Refused;
  }
  return m;
}

std::string check_pair_ok(const PairMessage &m, std::string_view hw, std::string_view built_in_pin) {
  if (m.kind != PairMessage::Kind::Ok)
    return "not a pair.ok";
  if (m.voice != hw)
    return "it gives no voice slot for this device (voice is '" + m.voice + "'): pair it as a voice device";
  auto b = normalize_pin(built_in_pin);
  if (m.pin.size() != 64 || !b || *b != m.pin)
    return "the server's pin isn't the built-in one";
  return "";
}

std::vector<std::string> code_clips(std::string_view code) {
  std::vector<std::string> out;
  if (!all_digits(code))
    return out;
  out.emplace_back("pairing_code");
  for (char c : code)
    out.push_back(std::string("digit_") + c);
  return out;
}

bool token_ok(std::string_view token) {
  if (token.empty() || token.size() > 128)
    return false;
  for (char c : token)
    if (c <= ' ' || c > '~')
      return false;
  return true;
}

}  // namespace hs_core
