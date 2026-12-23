// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "sounds.h"

#include <cmath>
#include <cstdlib>
#include <cstring>

#ifdef ESP_PLATFORM
#include <esp_heap_caps.h>
#endif

namespace hs_core {

void *big_alloc(size_t bytes) {
#ifdef ESP_PLATFORM
  void *p = heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  if (p != nullptr)
    return p;
#endif
  return std::malloc(bytes);
}

void big_free(void *p) {
#ifdef ESP_PLATFORM
  heap_caps_free(p);
#else
  std::free(p);
#endif
}

uint32_t crc32(const uint8_t *data, size_t len) {
  uint32_t c = 0xFFFFFFFFu;
  for (size_t i = 0; i < len; i++) {
    c ^= data[i];
    for (int k = 0; k < 8; k++)
      c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1u)));
  }
  return ~c;
}

namespace {
const int16_t kSteps[89] = {
    7,     8,     9,     10,    11,    12,    13,    14,    16,    17,    19,    21,    23,    25,    28,
    31,    34,    37,    41,    45,    50,    55,    60,    66,    73,    80,    88,    97,    107,   118,
    130,   143,   157,   173,   190,   209,   230,   253,   279,   307,   337,   371,   408,   449,   494,
    544,   598,   658,   724,   796,   876,   963,   1060,  1166,  1282,  1411,  1552,  1707,  1878,  2066,
    2272,  2499,  2749,  3024,  3327,  3660,  4026,  4428,  4871,  5358,  5894,  6484,  7132,  7845,  8630,
    9493,  10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767};
const int8_t kIndex[16] = {-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8};

inline void adpcm_step(uint8_t code, int32_t &pred, int32_t &idx) {
  const int32_t step = kSteps[idx];
  int32_t diff = step >> 3;
  if (code & 1)
    diff += step >> 2;
  if (code & 2)
    diff += step >> 1;
  if (code & 4)
    diff += step;
  pred = (code & 8) ? pred - diff : pred + diff;
  if (pred < -32768)
    pred = -32768;
  if (pred > 32767)
    pred = 32767;
  idx += kIndex[code];
  if (idx < 0)
    idx = 0;
  if (idx > 88)
    idx = 88;
}

uint16_t u16(const uint8_t *b) { return static_cast<uint16_t>(b[0] | (b[1] << 8)); }
uint32_t u32(const uint8_t *b) {
  return static_cast<uint32_t>(b[0]) | (static_cast<uint32_t>(b[1]) << 8) | (static_cast<uint32_t>(b[2]) << 16) |
         (static_cast<uint32_t>(b[3]) << 24);
}
}  // namespace

size_t adpcm_decode_block(const uint8_t *block, size_t bytes, int16_t *out) {
  if (bytes < 4)
    return 0;
  int32_t pred = static_cast<int16_t>(u16(block));
  int32_t idx = block[2] > 88 ? 88 : block[2];
  size_t n = 0;
  out[n++] = static_cast<int16_t>(pred);
  for (size_t i = 4; i < bytes; i++) {
    adpcm_step(block[i] & 0x0F, pred, idx);
    out[n++] = static_cast<int16_t>(pred);
    adpcm_step(block[i] >> 4, pred, idx);
    out[n++] = static_cast<int16_t>(pred);
  }
  return n;
}

std::optional<NsndHeader> parse_nsnd(const uint8_t *blob, size_t len, bool check_crc) {
  if (blob == nullptr || len < kNsndHeaderBytes || len > kNsndMaxBytes)
    return std::nullopt;
  if (std::memcmp(blob, "NSND", 4) != 0)
    return std::nullopt;
  if (u16(blob + 4) != 1 || u16(blob + 6) != 1 || blob[22] != 1)
    return std::nullopt;
  NsndHeader h;
  h.rate = u32(blob + 8);
  h.samples = u32(blob + 12);
  h.crc = u32(blob + 16);
  h.block_bytes = u16(blob + 20);
  h.flags = blob[23];
  size_t idlen = 0;
  while (idlen < 32 && blob[32 + idlen] != 0)
    idlen++;
  h.id.assign(reinterpret_cast<const char *>(blob + 32), idlen);
  if (h.block_bytes < 8 || h.rate < 8000 || h.rate > 48000 || h.samples == 0)
    return std::nullopt;
  if (static_cast<uint64_t>(h.samples) > static_cast<uint64_t>(len - kNsndHeaderBytes) * 2)
    return std::nullopt;
  if (check_crc && crc32(blob + kNsndHeaderBytes, len - kNsndHeaderBytes) != h.crc)
    return std::nullopt;
  return h;
}

bool valid_sound_id(std::string_view id) {
  if (id.empty() || id.size() > 32)
    return false;
  for (char c : id)
    if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-'))
      return false;
  return true;
}

bool sound_url_ok(std::string_view url, std::string_view host, uint16_t port) {
  if (host.empty() || port == 0)
    return false;
  const bool v6 = host.find(':') != std::string_view::npos;
  std::string origin = "https://";
  if (v6)
    origin += "[";
  origin += host;
  if (v6)
    origin += "]";
  origin += ":" + std::to_string(port) + "/";
  return url.size() > origin.size() && url.compare(0, origin.size(), origin) == 0;
}

bool media_url_ok(std::string_view url, std::string_view host) {
  if (host.empty())
    return false;
  std::string_view rest;
  if (url.substr(0, 7) == "http://")
    rest = url.substr(7);
  else if (url.substr(0, 8) == "https://")
    rest = url.substr(8);
  else
    return false;
  const size_t slash = rest.find('/');
  if (slash == std::string_view::npos)
    return false;
  std::string_view authority = rest.substr(0, slash), path = rest.substr(slash);
  if (authority.find('@') != std::string_view::npos)
    return false;  // no userinfo: "http://host@evil/..." is evil's
  std::string_view h = authority;
  if (!h.empty() && h[0] == '[') {  // an IPv6 literal
    const size_t close = h.find(']');
    if (close == std::string_view::npos)
      return false;
    const std::string_view after = h.substr(close + 1);
    if (!after.empty() && after[0] != ':')
      return false;
    h = h.substr(1, close - 1);
  } else {
    const size_t colon = h.find(':');
    if (colon != std::string_view::npos) {
      const std::string_view port = h.substr(colon + 1);
      if (port.empty() || port.size() > 5)
        return false;
      for (char c : port)
        if (c < '0' || c > '9')
          return false;
      h = h.substr(0, colon);
    }
  }
  if (h.size() != host.size())
    return false;
  for (size_t i = 0; i < h.size(); i++) {
    char a = h[i], b = host[i];
    if (a >= 'A' && a <= 'Z')
      a = char(a - 'A' + 'a');
    if (b >= 'A' && b <= 'Z')
      b = char(b - 'A' + 'a');
    if (a != b)
      return false;
  }
  constexpr std::string_view kPrefix = "/media/";
  if (path.size() <= kPrefix.size() || path.substr(0, kPrefix.size()) != kPrefix || path.size() > 200)
    return false;
  for (char c : path.substr(kPrefix.size()))
    if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '-'))
      return false;
  return true;
}

bool sound_hash_ok(std::string_view want, std::string_view have) {
  if (want.size() < 16 || want.size() > 64 || have.size() != 64)
    return false;
  for (size_t i = 0; i < want.size(); i++) {
    char c = want[i];
    if (c >= 'A' && c <= 'F')
      c = static_cast<char>(c - 'A' + 'a');
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')) || c != have[i])
      return false;
  }
  return true;
}

float volume_gain(int level) {
  if (level <= 0)
    return 0.0f;
  if (level > 8)
    level = 8;
  return std::pow(10.0f, static_cast<float>(level - 8) * 4.0f / 20.0f);
}

// ------------------------------------------------------------------------------------------------------------ loops
void PcmLoop::read(float *out, size_t n) {
  if (this->n_ == 0 || !this->data_) {
    for (size_t i = 0; i < n; i++)
      out[i] = 0.0f;
    return;
  }
  const int16_t *d = this->data_.get();
  for (size_t i = 0; i < n; i++) {
    out[i] = static_cast<float>(d[this->pos_]) / 32768.0f;
    if (++this->pos_ >= this->n_)
      this->pos_ = 0;
  }
}

NsndLoop::NsndLoop(std::shared_ptr<uint8_t> blob, size_t len, const NsndHeader &h, uint32_t out_rate)
    : blob_(std::move(blob)), len_(len), h_(h), out_rate_(out_rate) {
  this->per_block_ = 1 + (h.block_bytes - 4) * 2;
}

int16_t NsndLoop::sample_(uint32_t i) {
  const int32_t b = static_cast<int32_t>(i / this->per_block_);
  int slot = -1;
  for (int s = 0; s < 2; s++)
    if (this->cached_block_[s] == b)
      slot = s;
  if (slot < 0) {
    slot = this->next_slot_;
    this->next_slot_ ^= 1;
    this->cache_[slot].assign(this->per_block_, 0);
    const size_t off = kNsndHeaderBytes + static_cast<size_t>(b) * this->h_.block_bytes;
    size_t bytes = this->h_.block_bytes;
    if (off >= this->len_) {
      bytes = 0;
    } else if (off + bytes > this->len_) {
      bytes = this->len_ - off;
    }
    if (bytes >= 4)
      adpcm_decode_block(this->blob_.get() + off, bytes, this->cache_[slot].data());
    this->cached_block_[slot] = b;
  }
  return this->cache_[slot][i % this->per_block_];
}

void NsndLoop::read(float *out, size_t n) {
  const uint64_t src = this->h_.rate, dst = this->out_rate_, total = this->h_.samples;
  for (size_t k = 0; k < n; k++) {
    const uint64_t i = this->pos_ / dst;
    const float f = static_cast<float>(this->pos_ % dst) / static_cast<float>(dst);
    const int16_t a = this->sample_(static_cast<uint32_t>(i));
    const int16_t b = this->sample_(static_cast<uint32_t>((i + 1) % total));
    out[k] = (static_cast<float>(a) * (1.0f - f) + static_cast<float>(b) * f) / 32768.0f;
    this->pos_ += src;
    if (this->pos_ >= total * dst)
      this->pos_ -= total * dst;
  }
}

// -------------------------------------------------------------------------------------------------------- generated
std::optional<Recipe> recipe_for(std::string_view id) {
  if (id == "surf")
    return Recipe{Recipe::Noise::Surf, 0.0f};
  if (id == "fan")
    return Recipe{Recipe::Noise::Brown, 1800.0f};
  if (id == "brown")
    return Recipe{Recipe::Noise::Brown, 0.0f};
  if (id == "pink")
    return Recipe{Recipe::Noise::Pink, 0.0f};
  return std::nullopt;
}

std::vector<std::string> generated_ids() { return {"brown", "fan", "pink", "surf"}; }

namespace {
// Deterministic normal noise (xorshift64* and Box-Muller), as the Mac app's.
struct Noise {
  uint64_t state;
  bool has_spare = false;
  float spare = 0.0f;
  explicit Noise(uint64_t seed) : state(seed == 0 ? 0x9E3779B97F4A7C15ull : seed) {}
  float uniform() {
    state ^= state >> 12;
    state ^= state << 25;
    state ^= state >> 27;
    const uint64_t v = state * 2685821657736338717ull;
    return (static_cast<float>(v >> 40) + 0.5f) / 16777216.0f;
  }
  float normal() {
    if (has_spare) {
      has_spare = false;
      return spare;
    }
    const float u = uniform(), v = uniform();
    const float r = std::sqrt(-2.0f * std::log(u));
    spare = r * std::sin(6.2831853f * v);
    has_spare = true;
    return r * std::cos(6.2831853f * v);
  }
};

// A slow, irregular 0.25..1 envelope: one wave every 7-13 s, rising fast and falling slowly (generate.py's swell).
void apply_swell(float *x, size_t n, uint32_t rate, Noise &rng) {
  FloatBuf env(n, 0.0f);
  size_t t = 0;
  while (t < n) {
    const size_t length = static_cast<size_t>((7.0f + 6.0f * rng.uniform()) * static_cast<float>(rate));
    const float rise = 0.25f + (rng.uniform() * 0.1f - 0.05f);
    const float amp = 0.55f + 0.45f * rng.uniform();
    const size_t end = (t + length < n) ? t + length : n;
    for (size_t i = t; i < end; i++) {
      const float k = static_cast<float>(i - t) / static_cast<float>(length);
      float shape;
      if (k < rise) {
        const float s = std::sin(1.5707963f * k / rise);
        shape = s * s;
      } else {
        shape = std::exp(-(k - rise) * 3.5f);
      }
      const float v = amp * shape;
      if (v > env[i])
        env[i] = v;
    }
    const size_t step = static_cast<size_t>(static_cast<float>(length) * (0.75f + 0.25f * rng.uniform()));
    t += step > 0 ? step : 1;
  }
  for (size_t i = 0; i < n; i++)
    x[i] *= 0.25f + 0.75f * env[i];
}

// Second-order Butterworth low-pass (bilinear, as scipy's butter(2, hz, fs=rate)).
void lowpass(float *x, size_t n, float hz, uint32_t rate) {
  const float k = std::tan(3.14159265f * hz / static_cast<float>(rate));
  const float q = 0.70710678f;
  const float norm = 1.0f / (1.0f + k / q + k * k);
  const float b0 = k * k * norm, b1 = 2.0f * b0, b2 = b0;
  const float a1 = 2.0f * (k * k - 1.0f) * norm, a2 = (1.0f - k / q + k * k) * norm;
  float x1 = 0, x2 = 0, y1 = 0, y2 = 0;
  for (size_t i = 0; i < n; i++) {
    const float v = b0 * x[i] + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2;
    x2 = x1;
    x1 = x[i];
    y2 = y1;
    y1 = v;
    x[i] = v;
  }
}
}  // namespace

std::shared_ptr<int16_t> render_recipe(const Recipe &r, float seconds, uint32_t rate, size_t &samples_out,
                                       uint64_t seed) {
  samples_out = 0;
  const size_t n = static_cast<size_t>(seconds * static_cast<float>(rate));
  const size_t xfade = rate;  // a 1 s equal-power crossfade of the tail into the head
  if (n <= 2 * xfade)
    return nullptr;
  auto work = big_array<float>(n);
  if (!work)
    return nullptr;
  float *x = work.get();
  Noise rng(seed);
  switch (r.noise) {
    case Recipe::Noise::White:
      for (size_t i = 0; i < n; i++)
        x[i] = rng.normal();
      break;
    case Recipe::Noise::Pink:
    case Recipe::Noise::Surf: {
      // Paul Kellet's refined filter, as generate.py
      const float b[4] = {0.049922035f, -0.095993537f, 0.050612699f, -0.004408786f};
      const float a[4] = {1.0f, -2.494956002f, 2.017265875f, -0.522189400f};
      float x1 = 0, x2 = 0, x3 = 0, y1 = 0, y2 = 0, y3 = 0;
      for (size_t i = 0; i < n; i++) {
        const float w = rng.normal();
        const float y = b[0] * w + b[1] * x1 + b[2] * x2 + b[3] * x3 - a[1] * y1 - a[2] * y2 - a[3] * y3;
        x3 = x2;
        x2 = x1;
        x1 = w;
        y3 = y2;
        y2 = y1;
        y1 = y;
        x[i] = y * 8.0f;
      }
      if (r.noise == Recipe::Noise::Surf)
        apply_swell(x, n, rate, rng);
      break;
    }
    case Recipe::Noise::Brown: {
      float y = 0;
      for (size_t i = 0; i < n; i++) {
        y = rng.normal() + 0.995f * y;
        x[i] = y / 10.0f;
      }
      break;
    }
  }
  if (r.lowpass_hz > 0)
    lowpass(x, n, r.lowpass_hz, rate);
  float peak = 1e-9f;
  for (size_t i = 0; i < n; i++)
    peak = std::fabs(x[i]) > peak ? std::fabs(x[i]) : peak;
  const size_t out_n = n - xfade;  // seamless: drop the tail, crossfade it into the head
  auto out = big_array<int16_t>(out_n);
  if (!out)
    return nullptr;
  const float g = 0.5f / peak * 32767.0f;
  int16_t *o = out.get();
  for (size_t i = 0; i < out_n; i++) {
    float v;
    if (i < xfade) {
      const float t = 1.5707963f * static_cast<float>(i) / static_cast<float>(xfade - 1);
      v = x[i] * std::sin(t) + x[n - xfade + i] * std::cos(t);
    } else {
      v = x[i];
    }
    float s = v * g;
    s = s > 32767.0f ? 32767.0f : (s < -32768.0f ? -32768.0f : s);
    o[i] = static_cast<int16_t>(s);
  }
  samples_out = out_n;
  return out;
}

// ----------------------------------------------------------------------------------------------------------- assets
bool Assets::find_(std::string_view name, const uint8_t *&data, size_t &len) const {
  if (this->blob_ == nullptr || this->len_ < 6 || std::memcmp(this->blob_, "HSA1", 4) != 0)
    return false;
  const uint16_t count = u16(this->blob_ + 4);
  constexpr size_t kEntry = 24 + 4 + 4;
  if (6 + static_cast<size_t>(count) * kEntry > this->len_)
    return false;
  for (uint16_t i = 0; i < count; i++) {
    const uint8_t *e = this->blob_ + 6 + i * kEntry;
    size_t nl = 0;
    while (nl < 24 && e[nl] != 0)
      nl++;
    if (std::string_view(reinterpret_cast<const char *>(e), nl) != name)
      continue;
    const uint32_t off = u32(e + 24), l = u32(e + 28);
    if (static_cast<uint64_t>(off) + l > this->len_)
      return false;
    data = this->blob_ + off;
    len = l;
    return true;
  }
  return false;
}

bool Assets::has(std::string_view name) const {
  const uint8_t *d;
  size_t l;
  return this->find_(name, d, l);
}

Pcm Assets::decode(std::string_view name) const {
  const uint8_t *d;
  size_t l;
  Pcm out;
  if (!this->find_(name, d, l))
    return out;
  auto h = parse_nsnd(d, l, true);
  if (!h || h->rate != 16000)
    return out;
  const uint32_t per_block = 1 + (h->block_bytes - 4) * 2;
  out.resize(static_cast<size_t>((h->samples + per_block - 1) / per_block) * per_block);
  size_t n = 0;
  for (size_t off = kNsndHeaderBytes; off + 4 <= l && n + per_block <= out.size(); off += h->block_bytes) {
    const size_t bytes = (off + h->block_bytes <= l) ? h->block_bytes : l - off;
    n += adpcm_decode_block(d + off, bytes, out.data() + n);
  }
  out.resize(n < h->samples ? n : h->samples);
  return out;
}

}  // namespace hs_core
