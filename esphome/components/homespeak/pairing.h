// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// Finding Homespeak and pairing with it (docs/protocol.md, "Pairing"; docs/adding-a-device.md). Portable.
//
// The pin is built into the firmware, so the device never trusts on first use: an mDNS advert only says where a
// server is, and the device connects only if the certificate there is the built-in one (pin_matches on the full
// 64-hex pin, in the TLS handshake). The pair link gets a 6-digit code, which the device says through its speaker;
// someone approves it on Homespeak's Devices page and the device receives its token (kept in flash).
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace hs_core {

constexpr int kProtoMajor = 1;
constexpr int kProtoMinor = 10;  // 1.3: `board` and `variant` in hello; 1.4: the wake pre-roll (#82); 1.7: caps.notices (#95);
                                // 1.8: sound.fetch's full sha256 and same-origin rule (#26); 1.9: music (caps.media,
                                // media.*, D120); 1.10: the `diag` message and diag's heap_largest (#166)

// The device ID from the Wi-Fi MAC: the board's prefix and the last three bytes in lower-case hex
// ("satellite1-a1b2c3"). It is the pair link's hw and the name the device connects as. Never configured or stored:
// the prefix comes from the board, so two boards never share an ID and erasing the flash leaves it as it was.
std::string device_id_from_mac(std::string_view prefix, const uint8_t mac[6]);

// Lower-case hex of bytes.
std::string to_hex(const uint8_t *data, size_t len);

// A certificate pin as 16 or 64 lower-case hex digits; colons, spaces and either case are accepted. Nullopt
// otherwise.
std::optional<std::string> normalize_pin(std::string_view pin);

// True when the certificate whose SHA-256 is sha256_hex (64 lower-case hex) is the one want names (64 hex: equal;
// 16 hex: its prefix).
bool pin_matches(std::string_view sha256_hex, std::string_view want);

// "577f ea77 3c74 f5fa": the short pin as the Devices page shows it.
std::string short_pin_display(std::string_view pin);

// An mDNS advert (_homespeak._tcp TXT v, pin) is worth connecting to when it is version 1 and names the built-in
// certificate. The handshake checks the certificate again; this only skips other servers.
bool advert_matches(std::string_view v, std::string_view pin16, std::string_view built_in_pin);

struct ServerAddress {
  std::string host;
  uint16_t port = 8766;
};
// "wss://host[:port][/]" -> host and port (8766 by default). Only wss://: the pin needs TLS. Nullopt otherwise.
std::optional<ServerAddress> parse_server_url(std::string_view url);
// "wss://host:port" (IPv6 literals in brackets).
std::string server_url(const ServerAddress &a);

// {"t":"hello","proto":{...},"hw":...,"kind":"voice","fw":...,"name":...,"model":...}
std::string pair_hello(std::string_view hw, std::string_view fw, std::string_view model);

struct PairMessage {
  // Ping: the server's keep-alive; answer {"t":"pong"} (it closes a pair link silent for 30 s).
  enum class Kind { None, Code, Ok, Rejected, Expired, Refused, Ping };
  Kind kind = Kind::None;
  std::string code;      // Code: 6 digits
  std::string pin;       // Code: the short pin (16 hex); Ok: the full pin (64 hex). Lower case.
  uint32_t expires_s = 0;
  std::string token;     // Ok
  std::string device;    // Ok: the logical device
  std::string voice;     // Ok: the name for /v1/device?name= (must be this device's hw)
  std::string reason;    // Refused
};
// Unknown or malformed messages parse as None, and so do a pair.code without a 6-digit code and a pair.ok without a
// token, so the device keeps waiting rather than keep junk.
PairMessage parse_pair_message(std::string_view json);

// What to do with a pair.ok: keep the token only if it is for this device's voice slot and the server's full pin is
// the built-in one. Empty when it is fine, else why not.
std::string check_pair_ok(const PairMessage &m, std::string_view hw, std::string_view built_in_pin);

// The clips that say a code: "pairing_code", then one clip per digit ("digit_4", ...). Empty for a code that isn't
// all digits.
std::vector<std::string> code_clips(std::string_view code);

// The token a device may keep: printable ASCII with no spaces, 1 to 128 characters (it goes in a header).
bool token_ok(std::string_view token);

}  // namespace hs_core
