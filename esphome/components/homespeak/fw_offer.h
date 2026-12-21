// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// A firmware update offered by Homespeak (docs/protocol.md "Firmware updates", docs/plans/firmware-updates.md):
// `fw.offer` on the device link, checked before a byte is downloaded. The release manifest's Ed25519 signature is
// checked with the release key built in here (Homespeak chooses when, never what), the image for this board and
// variant is found in it, and the offer must name exactly that image. Portable: host-tested in esphome/tests. The
// screens' copy of this check is homespeak-hardware's src/core/fw_offer.
#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>

namespace hs_core {

// The release key's public half (core/firmware.py RELEASE_KEY, tools/firmware/release.py).
extern const uint8_t kFwReleaseKey[32];

struct FwOffer {
  std::string id;       // echoed in fw.progress / fw.result
  std::string version;  // what the device says as fw once it runs it
  std::string path;     // /v1/firmware/<id>.bin on the link's own host and port
  uint32_t size = 0;
  uint8_t sha256[32] = {};
  uint32_t build = 0;   // the release's CI run number, signed with it
};

struct FwCheck {
  bool ok = false;
  std::string error;
  FwOffer offer;
};

// `json` is the whole fw.offer message; `max_size` the free OTA slot.
FwCheck fw_check_offer(std::string_view json, std::string_view my_board, std::string_view my_variant,
                       size_t max_size, const uint8_t key[32] = kFwReleaseKey);
// {"t":"fw.cancel","id":...}: the id, or "" when the message isn't one.
std::string fw_cancel_id(std::string_view json);

std::string fw_progress_json(const std::string &id, int pct);
std::string fw_result_json(const std::string &id, bool ok, const std::string &error = "");
// What runs, its OTA state (valid, pending, new, usb, unknown) and what a rollback came back from.
std::string fw_state_json(const std::string &fw, const std::string &ota, const std::string &rolled_back_from);

bool fw_base64_decode(std::string_view in, std::string *out);
bool fw_hex32(std::string_view hex, uint8_t out[32]);

}  // namespace hs_core
