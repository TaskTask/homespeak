// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// `ota: - platform: homespeak` (ota.py): ESPHome's OTA backend built in, with nothing on the network to receive an
// image. No port, no password, no action.
#include "esphome/components/ota/ota_backend.h"
#include "esphome/core/log.h"

namespace esphome::homespeak {

class BackendOnlyOTA : public ota::OTAComponent {
 public:
  void dump_config() override {
    ESP_LOGCONFIG("homespeak.ota_backend", "Native OTA: none (no port, no password); updates by the signed pull path");
  }
};

}  // namespace esphome::homespeak
