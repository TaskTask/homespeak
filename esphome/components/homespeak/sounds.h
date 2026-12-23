// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// Sleep sounds and the device's own clips (docs/protocol.md, ".nsnd sleep-sound files"). Portable.
//
// - .nsnd files: a 64-byte header, then IMA ADPCM in independent 512-byte blocks. The decoder must match
//   src/homespeak/voice/sounds/adpcm.py bit for bit (tests/test_satellite1.py and esphome/tests check the golden
//   vector of tests/test_sounds.py).
// - Loops play at 16 kHz: a downloaded .nsnd (24 kHz) is decoded block by block as it plays, so a 1.4 MB file stays
//   1.4 MB; a generated sound (surf, fan, brown, pink) is rendered once into PSRAM.
// - Assets: the clips built into the firmware (wake chimes, the spoken pairing code), one blob made by __init__.py.
#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <cstdlib>
#include <vector>

namespace hs_core {

// Large buffers (sleep sounds, the speech queue) go to PSRAM on the device.
void *big_alloc(size_t bytes);
void big_free(void *p);
template<typename T> std::shared_ptr<T> big_array(size_t n) {
  T *p = static_cast<T *>(big_alloc(n * sizeof(T)));
  if (p == nullptr)
    return nullptr;
  return std::shared_ptr<T>(p, [](T *q) { big_free(q); });
}
// For std::vector: on the device plain malloc never uses PSRAM (CONFIG_SPIRAM_USE_CAPS_ALLOC), so anything larger
// than a few kB (clips, generated sounds) must come through here. Out of PSRAM is fatal, as std::bad_alloc would be.
template<typename T> struct BigAllocator {
  using value_type = T;
  BigAllocator() = default;
  template<typename U> BigAllocator(const BigAllocator<U> & /*other*/) {}
  T *allocate(size_t n) {
    void *p = big_alloc(n * sizeof(T));
    if (p == nullptr)
      std::abort();
    return static_cast<T *>(p);
  }
  void deallocate(T *p, size_t /*n*/) { big_free(p); }
  template<typename U> bool operator==(const BigAllocator<U> & /*other*/) const { return true; }
  template<typename U> bool operator!=(const BigAllocator<U> & /*other*/) const { return false; }
};
using Pcm = std::vector<int16_t, BigAllocator<int16_t>>;
using FloatBuf = std::vector<float, BigAllocator<float>>;

uint32_t crc32(const uint8_t *data, size_t len);

// Decodes one block (int16 first sample, u8 step index, u8 0, then nibbles, low first). Returns samples written
// (at most 1 + 2 * (bytes - 4)).
size_t adpcm_decode_block(const uint8_t *block, size_t bytes, int16_t *out);

struct NsndHeader {
  uint32_t rate = 0;
  uint32_t samples = 0;
  uint32_t crc = 0;
  uint16_t block_bytes = 0;
  uint8_t flags = 0;
  std::string id;
};
constexpr size_t kNsndHeaderBytes = 64;
constexpr size_t kNsndMaxBytes = 4u << 20;
// Checks the header as the laptop client does (codec 1, one channel, a plausible rate, no more samples than the data
// holds) and, with check_crc, the data's CRC32. Nullopt when anything is wrong.
std::optional<NsndHeader> parse_nsnd(const uint8_t *blob, size_t len, bool check_crc = true);

// A sound id the device keeps: 1 to 32 of a-z 0-9 _ -.
bool valid_sound_id(std::string_view id);

// sound.fetch rules (protocol 1.8, #26). The URL must be on the origin of the link: https://<host>:<port>/... with
// the host and port the device connected to (IPv6 literals in brackets), so the file comes over the same pinned
// TLS. Nothing else, not even another port on the same host.
bool sound_url_ok(std::string_view url, std::string_view host, uint16_t port);
// media.play's URL (protocol 1.9, D120): http:// or https:// on the host the link came in on (any port: the server
// sends its plain port, so the board's media source needn't open a second TLS session), path /media/ and an id of
// URL-safe characters. Nothing on another host, no query, no fragment, no userinfo.
bool media_url_ok(std::string_view url, std::string_view host);
// The hash a downloaded file must have: `want` is the server's `sha256` (64 hex, 1.8) or, from an older server, the
// 16-hex `hash` prefix; `have` is the file's sha256 as 64 lower-case hex. A `want` shorter than 16 hex (or none),
// longer than 64, or not hex, never matches.
bool sound_hash_ok(std::string_view want, std::string_view have);

// 0..8 -> linear gain: 8 is full scale, each step below is 4 dB, 0 is silent.
float volume_gain(int level);

// Something that loops at 16 kHz.
class LoopSource {
 public:
  virtual ~LoopSource() = default;
  virtual void read(float *out, size_t n) = 0;  // fills n samples, -1..1, wrapping at the end
};

// A PCM loop held in memory (a generated sound).
class PcmLoop : public LoopSource {
 public:
  PcmLoop(std::shared_ptr<int16_t> data, size_t n) : data_(std::move(data)), n_(n) {}
  void read(float *out, size_t n) override;
  size_t size() const { return this->n_; }

 protected:
  std::shared_ptr<int16_t> data_;
  size_t n_;
  size_t pos_ = 0;
};

// A .nsnd file decoded as it plays, resampled to 16 kHz by linear interpolation; the end joins the start.
class NsndLoop : public LoopSource {
 public:
  // blob holds a whole .nsnd file that parse_nsnd accepted.
  NsndLoop(std::shared_ptr<uint8_t> blob, size_t len, const NsndHeader &h, uint32_t out_rate = 16000);
  void read(float *out, size_t n) override;

 protected:
  int16_t sample_(uint32_t i);
  std::shared_ptr<uint8_t> blob_;
  size_t len_;
  NsndHeader h_;
  uint32_t out_rate_;
  uint32_t per_block_;
  uint64_t pos_ = 0;  // in 1/out_rate input samples
  int32_t cached_block_[2] = {-1, -1};
  std::vector<int16_t> cache_[2];
  uint8_t next_slot_ = 0;
};

// The generated sleep sounds (sounds.yaml `kind: generated`; tests/test_satellite1.py keeps this list in step).
struct Recipe {
  enum class Noise { White, Pink, Brown, Surf };
  Noise noise;
  float lowpass_hz;  // 0: none
};
std::optional<Recipe> recipe_for(std::string_view id);
std::vector<std::string> generated_ids();
// Renders a recipe as a seamless loop of `seconds` at `rate` (float maths, deterministic for a seed).
std::shared_ptr<int16_t> render_recipe(const Recipe &r, float seconds, uint32_t rate, size_t &samples_out,
                                       uint64_t seed = 1);

// The clips built into the firmware: "HSA1", u16 count, then per entry a 24-byte name, u32 offset, u32 length (from
// the blob's start), then the data. Each entry is a .nsnd file at 16 kHz.
class Assets {
 public:
  void set(const uint8_t *blob, size_t len) {
    this->blob_ = blob;
    this->len_ = len;
  }
  // The clip as 16 kHz PCM, or empty if there's no such clip.
  Pcm decode(std::string_view name) const;
  bool has(std::string_view name) const;

 protected:
  bool find_(std::string_view name, const uint8_t *&data, size_t &len) const;
  const uint8_t *blob_ = nullptr;
  size_t len_ = 0;
};

}  // namespace hs_core
