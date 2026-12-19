// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// SHA-256 (FIPS 180-4), small and portable: the certificate pin and the sleep sounds' hashes.
#include <cstddef>
#include <cstdint>
#include <string>

namespace hs_core {

class Sha256 {
 public:
  Sha256();
  void update(const uint8_t *data, size_t len);
  void finish(uint8_t out[32]);

 protected:
  void block_(const uint8_t *p);
  uint32_t h_[8];
  uint8_t buf_[64];
  size_t fill_ = 0;
  uint64_t bits_ = 0;
};

// Lower-case hex of the SHA-256 of data (64 digits).
std::string sha256_hex(const uint8_t *data, size_t len);

}  // namespace hs_core
