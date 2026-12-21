// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "fw_offer.h"

#include <ArduinoJson.h>

#include <cstring>

extern "C" {
#include "monocypher-ed25519.h"
}

namespace hs_core {

// kqRKiBMxXEjGFAt0MQU/hrrvJYFEv8IgKfnEjv2IaUU= (base64), the release key.
const uint8_t kFwReleaseKey[32] = {0x92, 0xa4, 0x4a, 0x88, 0x13, 0x31, 0x5c, 0x48, 0xc6, 0x14, 0x0b,
                                   0x74, 0x31, 0x05, 0x3f, 0x86, 0xba, 0xef, 0x25, 0x81, 0x44, 0xbf,
                                   0xc2, 0x20, 0x29, 0xf9, 0xc4, 0x8e, 0xfd, 0x88, 0x69, 0x45};

namespace {

constexpr size_t kMaxManifest = 64 * 1024;

int b64_value(char c) {
  if (c >= 'A' && c <= 'Z') return c - 'A';
  if (c >= 'a' && c <= 'z') return c - 'a' + 26;
  if (c >= '0' && c <= '9') return c - '0' + 52;
  if (c == '+') return 62;
  if (c == '/') return 63;
  return -1;
}

FwCheck refuse(FwCheck c, const char* why) {
  c.ok = false;
  c.error = why;
  return c;
}

bool safe_path(const std::string &p) {
  if (p.rfind("/v1/firmware/", 0) != 0 || p.size() > 120) return false;
  for (char ch : p) {
    const bool ok = (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9') || ch == '/' ||
                    ch == '-' || ch == '_' || ch == '.';
    if (!ok) return false;
  }
  return p.find("..") == std::string::npos;
}

}  // namespace

bool fw_base64_decode(std::string_view in, std::string* out) {
  out->clear();
  uint32_t acc = 0;
  int bits = 0;
  size_t pad = 0;
  for (char c : in) {
    if (c == '=') {
      ++pad;
      continue;
    }
    if (c == '\n' || c == '\r') continue;
    const int v = b64_value(c);
    if (v < 0 || pad > 0) return false;
    acc = (acc << 6) | static_cast<uint32_t>(v);
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      out->push_back(static_cast<char>((acc >> bits) & 0xFF));
    }
  }
  return pad <= 2;
}

bool fw_hex32(std::string_view hex, uint8_t out[32]) {
  if (hex.size() != 64) return false;
  for (size_t i = 0; i < 32; ++i) {
    int v = 0;
    for (int k = 0; k < 2; ++k) {
      const char c = hex[2 * i + k];
      int d = (c >= '0' && c <= '9') ? c - '0' : (c >= 'a' && c <= 'f') ? c - 'a' + 10 : -1;
      if (d < 0) return false;
      v = v * 16 + d;
    }
    out[i] = static_cast<uint8_t>(v);
  }
  return true;
}

FwCheck fw_check_offer(std::string_view json, std::string_view my_board, std::string_view my_variant,
                       size_t max_size, const uint8_t key[32]) {
  FwCheck c;
  JsonDocument doc;
  if (deserializeJson(doc, json.data(), json.size()) || std::string(doc["t"] | "") != "fw.offer") {
    return refuse(c, "not an offer");
  }
  c.offer.id = doc["id"] | "";
  c.offer.path = doc["path"] | "";
  if (c.offer.id.empty() || c.offer.id.size() > 64) return refuse(c, "bad offer id");
  if (!safe_path(c.offer.path)) return refuse(c, "bad path");
  std::string manifest, sig;
  const char* m64 = doc["manifest"] | "";
  if (std::strlen(m64) > kMaxManifest * 2 || !fw_base64_decode(m64, &manifest) || manifest.empty() ||
      manifest.size() > kMaxManifest) {
    return refuse(c, "bad manifest");
  }
  if (!fw_base64_decode(doc["sig"] | "", &sig) || sig.size() != 64) return refuse(c, "bad signature");
  // The signature first: nothing in the manifest counts until it is the release key's.
  if (crypto_ed25519_check(reinterpret_cast<const uint8_t*>(sig.data()), key,
                           reinterpret_cast<const uint8_t*>(manifest.data()), manifest.size()) != 0) {
    return refuse(c, "the manifest's signature isn't the release key's");
  }
  JsonDocument m;
  if (deserializeJson(m, manifest) || (m["schema"] | 0) != 1) return refuse(c, "unknown manifest");
  JsonObject mine;
  for (JsonObject im : m["images"].as<JsonArray>()) {
    if (my_board == (im["board"] | "") && my_variant == (im["variant"] | "")) {
      mine = im;
      break;
    }
  }
  if (mine.isNull()) return refuse(c, "the release has no image for this board");
  // The offer must name exactly the signed image: its version, size and sha256.
  const std::string version = mine["version"] | "";
  const std::string hex = mine["sha256"] | "";
  const uint32_t size = mine["size"] | 0u;
  if (version.empty() || version != std::string(doc["version"] | "") || hex != std::string(doc["sha256"] | "") ||
      size != (doc["size"] | 0u)) {
    return refuse(c, "the offer doesn't match the signed manifest");
  }
  if (!fw_hex32(hex, c.offer.sha256)) return refuse(c, "bad sha256");
  if (size == 0 || size > max_size) return refuse(c, "the image doesn't fit the free slot");
  // The CI run number, a JSON integer (scripts/fw_release.py --build).
  c.offer.build = m["build"].is<uint32_t>() ? m["build"].as<uint32_t>() : 0;
  if (c.offer.build == 0) return refuse(c, "the manifest has no build number");
  c.offer.version = version;
  c.offer.size = size;
  c.ok = true;
  return c;
}

std::string fw_cancel_id(std::string_view json) {
  JsonDocument doc;
  if (deserializeJson(doc, json.data(), json.size()) || std::string(doc["t"] | "") != "fw.cancel") return "";
  return doc["id"] | "";
}

std::string fw_progress_json(const std::string &id, int pct) {
  JsonDocument d;
  d["t"] = "fw.progress";
  d["id"] = id;
  d["pct"] = pct;
  std::string out;
  serializeJson(d, out);
  return out;
}

std::string fw_result_json(const std::string &id, bool ok, const std::string &error) {
  JsonDocument d;
  d["t"] = "fw.result";
  d["id"] = id;
  d["ok"] = ok;
  if (!error.empty()) d["error"] = error;
  std::string out;
  serializeJson(d, out);
  return out;
}

std::string fw_state_json(const std::string &fw, const std::string &ota, const std::string &rolled_back_from) {
  JsonDocument d;
  d["t"] = "fw.state";
  d["fw"] = fw;
  d["ota"] = ota;
  if (!rolled_back_from.empty()) d["rolled_back_from"] = rolled_back_from;
  std::string out;
  serializeJson(d, out);
  return out;
}

}  // namespace hs_core
