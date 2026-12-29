// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
//
// Host tests for the homespeak component's portable core (esphome/components/homespeak: everything but
// homespeak.* and ws_link.*, which need ESP-IDF): the wire format,
// pairing, SHA-256, the firmware update offer check (a manifest signed by a test key, an RFC 8032 vector), the ADPCM decoder (the golden vector of tests/test_sounds.py), the mixer and the protocol state
// machine against a fake link, and the mic gain's limiter. Built and run by esphome/tests/run.sh (CI: the satellite1 workflow).
#include <ArduinoJson.h>

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include "fw_offer.h"
#include "fw_offer_fixture.h"
#include "micgain.h"
#include "mixer.h"
#include "pairing.h"
#include "reconnect.h"
#include "satellite.h"
#include "sha256.h"
#include "sounds.h"
#include "wire.h"

extern "C" {
#include "monocypher-ed25519.h"
}

using namespace hs_core;

static int g_failed = 0, g_checks = 0;
#define CHECK(cond)                                                       \
  do {                                                                    \
    g_checks++;                                                           \
    if (!(cond)) {                                                        \
      g_failed++;                                                         \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);         \
    }                                                                     \
  } while (0)
#define CHECK_EQ(a, b)                                                                                   \
  do {                                                                                                   \
    g_checks++;                                                                                          \
    if (!((a) == (b))) {                                                                                 \
      g_failed++;                                                                                        \
      std::printf("FAIL %s:%d: %s == %s\n", __FILE__, __LINE__, #a, #b);                                 \
    }                                                                                                    \
  } while (0)

static const char *kPin = "577fea773c74f5fa9ee89f43b9c62a610663e11d9745d66f7a3f0c8e9bb61578";

// ------------------------------------------------------------------------------------------------------- helpers
static JsonDocument parse(const std::string &s) {
  JsonDocument d;
  deserializeJson(d, s);
  return d;
}

// An .nsnd file (as sounds/nsnd.py writes it) from PCM, with a hand-rolled IMA ADPCM encoder that matches adpcm.py.
static std::vector<uint8_t> make_nsnd(const std::vector<int16_t> &x, uint32_t rate, const char *id) {
  static const int kSteps[89] = {
      7,     8,     9,     10,    11,    12,    13,    14,    16,    17,    19,    21,    23,    25,    28,
      31,    34,    37,    41,    45,    50,    55,    60,    66,    73,    80,    88,    97,    107,   118,
      130,   143,   157,   173,   190,   209,   230,   253,   279,   307,   337,   371,   408,   449,   494,
      544,   598,   658,   724,   796,   876,   963,   1060,  1166,  1282,  1411,  1552,  1707,  1878,  2066,
      2272,  2499,  2749,  3024,  3327,  3660,  4026,  4428,  4871,  5358,  5894,  6484,  7132,  7845,  8630,
      9493,  10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767};
  static const int kIdx[16] = {-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8};
  std::vector<uint8_t> data;
  const size_t per = 1017;
  int idx = 0;
  for (size_t b = 0; b < x.size(); b += per) {
    std::vector<int> blk(x.begin() + b, x.begin() + std::min(x.size(), b + per));
    while (blk.size() < per)
      blk.push_back(blk.empty() ? 0 : blk.back());
    int pred = blk[0];
    data.push_back(pred & 0xFF);
    data.push_back((pred >> 8) & 0xFF);
    data.push_back(idx);
    data.push_back(0);
    std::vector<int> nib;
    for (size_t i = 1; i < per; i++) {
      int step = kSteps[idx], diff = blk[i] - pred, code = 0;
      if (diff < 0) {
        code = 8;
        diff = -diff;
      }
      if (diff >= step) {
        code |= 4;
        diff -= step;
      }
      if (diff >= step >> 1) {
        code |= 2;
        diff -= step >> 1;
      }
      if (diff >= step >> 2)
        code |= 1;
      int d = step >> 3;
      if (code & 1)
        d += step >> 2;
      if (code & 2)
        d += step >> 1;
      if (code & 4)
        d += step;
      pred = (code & 8) ? pred - d : pred + d;
      pred = pred < -32768 ? -32768 : (pred > 32767 ? 32767 : pred);
      idx = std::min(88, std::max(0, idx + kIdx[code]));
      nib.push_back(code);
    }
    for (size_t i = 0; i < nib.size(); i += 2)
      data.push_back(nib[i] | (nib[i + 1] << 4));
  }
  std::vector<uint8_t> out(64, 0);
  std::memcpy(out.data(), "NSND", 4);
  auto put16 = [&](size_t o, uint16_t v) {
    out[o] = v & 0xFF;
    out[o + 1] = v >> 8;
  };
  auto put32 = [&](size_t o, uint32_t v) {
    for (int i = 0; i < 4; i++)
      out[o + i] = (v >> (8 * i)) & 0xFF;
  };
  put16(4, 1);
  put16(6, 1);
  put32(8, rate);
  put32(12, static_cast<uint32_t>(x.size()));
  put32(16, crc32(data.data(), data.size()));
  put16(20, 512);
  out[22] = 1;
  out[23] = 1;
  std::memcpy(out.data() + 32, id, std::strlen(id));
  out.insert(out.end(), data.begin(), data.end());
  return out;
}

static std::vector<uint8_t> make_bundle(const std::vector<std::pair<std::string, std::vector<uint8_t>>> &clips) {
  std::vector<uint8_t> out = {'H', 'S', 'A', '1', static_cast<uint8_t>(clips.size()), 0};
  size_t off = 6 + clips.size() * 32;
  for (const auto &c : clips) {
    uint8_t e[32] = {0};
    std::memcpy(e, c.first.data(), c.first.size());
    for (int i = 0; i < 4; i++) {
      e[24 + i] = (off >> (8 * i)) & 0xFF;
      e[28 + i] = (c.second.size() >> (8 * i)) & 0xFF;
    }
    out.insert(out.end(), e, e + 32);
    off += c.second.size();
  }
  for (const auto &c : clips)
    out.insert(out.end(), c.second.begin(), c.second.end());
  return out;
}

struct FakeIO : SatelliteIO {
  std::vector<std::string> sent;
  std::vector<std::vector<uint8_t>> frames;
  std::vector<std::string> fetches, generates;
  bool linked = true;
  bool mic = false;
  bool no_psram = false;  // alloc_big fails, as on a board without the memory
  int big_allocs = 0;
  void *alloc_big(size_t bytes) override {
    big_allocs++;
    return no_psram ? nullptr : std::malloc(bytes);
  }
  std::vector<std::string> logs;
  bool send_text(const std::string &json) override {
    if (!linked)
      return false;
    sent.push_back(json);
    return true;
  }
  bool send_binary(const uint8_t *data, size_t len) override {
    frames.emplace_back(data, data + len);
    return linked;
  }
  void fetch_sound(const std::string &id, const std::string &url, const std::string &hash) override {
    fetches.push_back(id + " " + url + " " + hash);
  }
  void generate_sound(const std::string &id) override { generates.push_back(id); }
  // kept across restarts (#28): what was saved, and the wall clock the test sets (none by default)
  std::vector<std::string> saves;
  std::optional<double> wall;
  void save_state(const std::string &blob) override { saves.push_back(blob); }
  std::optional<double> wall_time() override { return wall; }
  void set_mic(bool on) override { mic = on; }
  void log(int, const std::string &m) override { logs.push_back(m); }
  // the board's music player (1.9): what it was told, in order
  std::vector<std::string> media;
  void media_play(const std::string &url) override { media.push_back("play " + url); }
  void media_pause() override { media.push_back("pause"); }
  void media_resume() override { media.push_back("resume"); }
  void media_stop() override { media.push_back("stop"); }
  // the last message of type t, or an empty document
  JsonDocument last(const std::string &t) {
    for (auto it = sent.rbegin(); it != sent.rend(); ++it) {
      auto d = parse(*it);
      if (std::string(d["t"] | "") == t)
        return d;
    }
    return JsonDocument();
  }
  int count(const std::string &t) {
    int n = 0;
    for (auto &s : sent)
      if (std::string(parse(s)["t"] | "") == t)
        n++;
    return n;
  }
};

// ------------------------------------------------------------------------------------------------------- tests
static void test_wire() {
  int16_t pcm[kFrameSamples];
  for (size_t i = 0; i < kFrameSamples; i++)
    pcm[i] = static_cast<int16_t>(i * 100 - 16000);
  uint8_t buf[kMicFrameBytes];
  pack_mic_frame(7, 0x1234, pcm, buf);
  CHECK_EQ(buf[0], 0x01);
  CHECK_EQ(buf[1], 7);
  CHECK_EQ(buf[2], 0x34);
  CHECK_EQ(buf[3], 0x12);
  AudioFrame f;
  CHECK(parse_frame(buf, sizeof(buf), f));
  CHECK_EQ(f.samples, kFrameSamples);
  CHECK_EQ(f.seq, 0x1234);
  CHECK_EQ(static_cast<int16_t>(f.pcm[2] | (f.pcm[3] << 8)), pcm[1]);
  CHECK(!parse_frame(buf, 3, f));
  CHECK(!parse_frame(buf, 7, f));  // odd PCM
  uint8_t bad[6] = {9, 0, 0, 0, 0, 0};
  CHECK(!parse_frame(bad, 6, f));

  MicFramer fr;
  int frames = 0;
  std::vector<int16_t> chunk(500, 1);
  for (int i = 0; i < 4; i++)
    fr.push(chunk.data(), chunk.size(), [&](const int16_t *) { frames++; });
  CHECK_EQ(frames, 6);  // 2000 samples: six whole 320-sample frames, 80 left
}

static void test_pairing() {
  const uint8_t mac[6] = {0x24, 0x0a, 0xc4, 0xD1, 0xB8, 0x04};
  CHECK_EQ(device_id_from_mac("satellite1-", mac), std::string("satellite1-d1b804"));
  CHECK_EQ(*normalize_pin("57:7F:EA:77:3C:74:F5:FA"), std::string("577fea773c74f5fa"));
  CHECK(!normalize_pin("577fea77"));
  CHECK(!normalize_pin("577fea773c74f5fz"));
  CHECK(pin_matches(kPin, "577fea773c74f5fa"));
  CHECK(pin_matches(kPin, kPin));
  CHECK(!pin_matches(kPin, "577fea773c74f5fb"));
  CHECK(!pin_matches("577fea773c74f5fa", "577fea773c74f5fa"));  // the certificate's is always 64
  CHECK_EQ(short_pin_display(kPin), std::string("577f ea77 3c74 f5fa"));
  CHECK(advert_matches("1", "577FEA773C74F5FA", kPin));
  CHECK(!advert_matches("2", "577fea773c74f5fa", kPin));
  CHECK(!advert_matches("1", "0000000000000000", kPin));

  auto a = parse_server_url("wss://homespeak.lan:9000/");
  CHECK(a && a->host == "homespeak.lan" && a->port == 9000);
  auto b = parse_server_url("wss://10.0.0.5");
  CHECK(b && b->host == "10.0.0.5" && b->port == 8766);
  auto c = parse_server_url("wss://[fd00::1]:8766");
  CHECK(c && c->host == "fd00::1");
  CHECK_EQ(server_url(*c), std::string("wss://[fd00::1]:8766"));
  CHECK(!parse_server_url("ws://10.0.0.5:8765"));
  CHECK(!parse_server_url("wss://h:0"));
  CHECK(!parse_server_url("wss://h:99999"));
  CHECK(!parse_server_url("wss://user@h"));
  CHECK(!parse_server_url("wss://h/v1/device"));

  auto hello = parse(pair_hello("satellite1-d1b804", "1.0", "satellite1"));
  CHECK_EQ(std::string(hello["t"] | ""), std::string("hello"));
  CHECK_EQ(std::string(hello["kind"] | ""), std::string("voice"));
  CHECK_EQ(std::string(hello["hw"] | ""), std::string("satellite1-d1b804"));
  CHECK_EQ(std::string(hello["name"] | ""), std::string("satellite1-d1b804"));
  CHECK_EQ(std::string(hello["model"] | ""), std::string("satellite1"));
  CHECK_EQ(hello["proto"]["major"].as<int>(), 1);

  auto code = parse_pair_message(R"({"t":"pair.code","code":"012345","pin":"577FEA773C74F5FA","expires_in":600})");
  CHECK(code.kind == PairMessage::Kind::Code);
  CHECK_EQ(code.code, std::string("012345"));
  CHECK_EQ(code.pin, std::string("577fea773c74f5fa"));
  CHECK(parse_pair_message(R"({"t":"pair.code","code":"12345"})").kind == PairMessage::Kind::None);
  // the server closes a pair link that doesn't answer its ping within 30 s (a new code each time)
  CHECK(parse_pair_message(R"({"t":"ping"})").kind == PairMessage::Kind::Ping);
  CHECK(parse_pair_message(R"({"t":"pair.code","code":"12345a"})").kind == PairMessage::Kind::None);
  CHECK(parse_pair_message("not json").kind == PairMessage::Kind::None);
  CHECK(parse_pair_message(R"({"t":"pair.ok","pin":"x"})").kind == PairMessage::Kind::None);  // no token
  auto ok = parse_pair_message(std::string(R"({"t":"pair.ok","token":"abc_DEF-123","device":"kitchen",)") +
                               R"("voice":"satellite1-d1b804","screen":null,"pin":")" + kPin + "\"}");
  CHECK(ok.kind == PairMessage::Kind::Ok);
  CHECK_EQ(check_pair_ok(ok, "satellite1-d1b804", kPin), std::string());
  CHECK(!check_pair_ok(ok, "satellite1-000000", kPin).empty());
  PairMessage other = ok;
  other.pin = std::string(64, 'a');
  CHECK(!check_pair_ok(other, "satellite1-d1b804", kPin).empty());  // another server's certificate
  CHECK(parse_pair_message(R"({"t":"pair.rejected"})").kind == PairMessage::Kind::Rejected);
  CHECK(parse_pair_message(R"({"t":"pair.expired"})").kind == PairMessage::Kind::Expired);
  CHECK_EQ(parse_pair_message(R"({"t":"pair.refused","reason":"too many"})").reason, std::string("too many"));

  auto clips = code_clips("409");
  CHECK_EQ(clips.size(), 4u);
  CHECK_EQ(clips[0], std::string("pairing_code"));
  CHECK_EQ(clips[1], std::string("digit_4"));
  CHECK(code_clips("4a9").empty());
  CHECK(token_ok("abc_DEF-123"));
  CHECK(!token_ok("a b"));
  CHECK(!token_ok("a\r\nX-Evil: 1"));
  CHECK(!token_ok(""));
}

static void test_sha256() {
  const char *abc = "abc";
  CHECK_EQ(sha256_hex(reinterpret_cast<const uint8_t *>(abc), 3),
           std::string("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"));
  CHECK_EQ(sha256_hex(nullptr, 0), std::string("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"));
  std::string m(1000, 'a');
  Sha256 s;
  for (int i = 0; i < 1000; i++)
    s.update(reinterpret_cast<const uint8_t *>(m.data()), m.size());
  uint8_t d[32];
  s.finish(d);
  CHECK_EQ(to_hex(d, 32), std::string("cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0"));
}

static void test_sounds() {
  const char *check = "123456789";
  CHECK_EQ(crc32(reinterpret_cast<const uint8_t *>(check), 9), 0xCBF43926u);
  // tests/test_sounds.py's golden vector: the first 12 bytes of the encoding decode to these.
  const uint8_t enc[12] = {0x00, 0x00, 0x00, 0x00, 0x77, 0x77, 0xf7, 0xff, 0x97, 0x80, 0x00, 0x08};
  int16_t out[32];
  const size_t n = adpcm_decode_block(enc, sizeof(enc), out);
  CHECK_EQ(n, 17u);
  const int16_t want[12] = {0, 11, 41, 104, 240, 533, -98, -1455, -4365, 1871, -803, 7};
  for (int i = 0; i < 12; i++)
    CHECK_EQ(out[i], want[i]);

  CHECK(valid_sound_id("ocean"));
  CHECK(!valid_sound_id("../x"));
  CHECK(!valid_sound_id(""));
  CHECK(std::fabs(volume_gain(8) - 1.0f) < 1e-6f);
  CHECK(std::fabs(volume_gain(7) - std::pow(10.0f, -0.2f)) < 1e-6f);
  CHECK_EQ(volume_gain(0), 0.0f);

  std::vector<int16_t> tone(4800);  // 0.2 s: 100 whole cycles of 500 Hz
  for (size_t i = 0; i < tone.size(); i++)
    tone[i] = static_cast<int16_t>(8000 * std::sin(2 * M_PI * 500 * i / 24000.0));
  auto blob = make_nsnd(tone, 24000, "rain");
  auto h = parse_nsnd(blob.data(), blob.size());
  CHECK(h && h->rate == 24000 && h->samples == 4800 && h->id == "rain");
  auto bad = blob;
  bad[100] ^= 0xFF;
  CHECK(!parse_nsnd(bad.data(), bad.size()));  // CRC
  CHECK(!parse_nsnd(blob.data(), 40));
  // decoded and resampled to 16 kHz, a loop of 4800 samples at 24 kHz is 3200 at 16 kHz
  auto shared = std::shared_ptr<uint8_t>(new uint8_t[blob.size()], std::default_delete<uint8_t[]>());
  std::memcpy(shared.get(), blob.data(), blob.size());
  NsndLoop loop(shared, blob.size(), *h);
  std::vector<float> o(3200 * 2);
  loop.read(o.data(), o.size());
  float peak = 0;
  for (float v : o)
    peak = std::max(peak, std::fabs(v));
  CHECK(peak > 0.2f && peak < 0.3f);
  CHECK(std::fabs(o[10] - o[3210]) < 0.02f);  // it loops

  size_t gn = 0;
  auto surf = render_recipe(*recipe_for("surf"), 5.0f, 16000, gn);
  CHECK(surf && gn == 4 * 16000);
  int16_t speak = 0;
  for (size_t i = 0; i < gn; i++)
    speak = std::max<int16_t>(speak, static_cast<int16_t>(std::abs(surf.get()[i])));
  CHECK(speak > 10000 && speak <= 16384);
  CHECK(!recipe_for("ocean"));
  CHECK_EQ(generated_ids().size(), 4u);

  std::vector<int16_t> beep(800, 1000);
  auto clip = make_nsnd(beep, 16000, "wake_soft");
  auto bundle = make_bundle({{"wake_soft", clip}});
  Assets assets;
  assets.set(bundle.data(), bundle.size());
  CHECK(assets.has("wake_soft"));
  CHECK(!assets.has("wake_bell"));
  CHECK_EQ(assets.decode("wake_soft").size(), 800u);
}

// -------------------------------------------------------------------------------------------------- mic gain
static std::vector<int16_t> sine(double dbfs, double hz, double seconds) {
  std::vector<int16_t> x(static_cast<size_t>(seconds * 16000));
  const double a = 32767.0 * std::pow(10.0, dbfs / 20.0);
  for (size_t i = 0; i < x.size(); i++)
    x[i] = static_cast<int16_t>(std::lrint(a * std::sin(2 * M_PI * hz * i / 16000.0)));
  return x;
}

static int peak(const std::vector<int16_t> &x, size_t from = 0) {
  int p = 0;
  for (size_t i = from; i < x.size(); i++)
    p = std::max(p, std::abs(static_cast<int>(x[i])));
  return p;
}

static void test_micgain() {
  const int ceiling = static_cast<int>(32767.0 * std::pow(10.0, -1.0 / 20.0));  // -1 dBFS
  // quiet speech (the room's misheard turns peak at -33 to -54 dBFS): boosted x4 (+12 dB), untouched otherwise
  {
    MicGain g(4.0f);
    auto x = sine(-33.0, 440, 0.5);
    const int in = peak(x);
    g.process(x.data(), x.size());
    CHECK(std::abs(peak(x) - 4 * in) <= 2);
    CHECK_EQ(g.current(), 4.0f);
  }
  // the loud turn (-8 dBFS): x4 would be +4 dBFS; ESPHome's gain_factor would clip it, the limiter holds it under
  // the ceiling, and still loud (within 1 dB of it)
  {
    auto x = sine(-8.0, 300, 1.0);
    size_t would_clip = 0;
    for (int16_t v : x)
      would_clip += std::abs(4 * static_cast<int>(v)) > 32767;
    CHECK(would_clip > 1000);
    MicGain g(4.0f);
    g.process(x.data(), x.size());
    CHECK(peak(x) <= ceiling);
    CHECK(peak(x, 1600) >= static_cast<int>(ceiling * 0.89));
    size_t at_full_scale = 0;
    for (int16_t v : x)
      at_full_scale += v == 32767 || v == -32768;
    CHECK_EQ(at_full_scale, 0u);
    CHECK(g.current() < 4.0f);
    // then quiet again: the boost comes back within half a second
    auto q = sine(-40.0, 440, 0.5);
    g.process(q.data(), q.size());
    CHECK(g.current() > 3.9f);
  }
  // full scale in, in chunks of any size: never past the ceiling, no wrap-around
  {
    MicGain g(16.0f);
    std::vector<int16_t> x(4000);
    for (size_t i = 0; i < x.size(); i++)
      x[i] = (i / 7) % 2 ? 32767 : -32768;
    for (size_t i = 0; i < x.size(); i += 37)
      g.process(x.data() + i, std::min<size_t>(37, x.size() - i));
    CHECK(peak(x) <= ceiling);
  }
  // gain 1: the audio as it came; a gain outside 1..16 is clamped; reset starts the next turn at the full boost
  {
    MicGain g(1.0f);
    auto x = sine(-3.0, 200, 0.1);
    auto y = x;
    g.process(y.data(), y.size());
    CHECK(x == y);
    MicGain lo(0.2f), hi(100.0f);
    CHECK_EQ(lo.gain(), 1.0f);
    CHECK_EQ(hi.gain(), 16.0f);
    MicGain r(4.0f);
    auto l = sine(-6.0, 300, 0.2);
    r.process(l.data(), l.size());
    CHECK(r.current() < 4.0f);
    r.reset();
    CHECK_EQ(r.current(), 4.0f);
  }
}

static void test_mixer() {
  Mixer m(16000, 1);
  int16_t out[320];
  CHECK(!m.active(0));
  std::vector<uint8_t> pcm(640);
  for (size_t i = 0; i < 320; i++) {
    pcm[2 * i] = 0x10;  // 0x1000
    pcm[2 * i + 1] = 0x10;
  }
  m.add_speech(pcm.data(), 320);
  CHECK(m.active(0));
  CHECK(std::fabs(m.speech_pending_s() - 0.02) < 1e-9);
  m.render(out, 320, 0);
  CHECK(std::abs(out[10] - 0x1010) <= 1);
  CHECK(!m.active(0));
  // the speech queue holds at most its capacity
  for (int i = 0; i < 100; i++)
    m.add_speech(pcm.data(), 320);
  CHECK(m.speech_pending_s() <= 1.0);
  m.clear_speech();
  CHECK_EQ(m.speech_pending_s(), 0.0);

  // the ring: a burst, held quiet while someone talks, stopped
  m.ring(10, false, 100);
  CHECK(m.ringing(100));
  m.render(out, 320, 100);
  int peak = 0;
  for (int16_t v : out)
    peak = std::max(peak, std::abs(static_cast<int>(v)));
  CHECK(peak > 1000);
  m.hold_ring(true);
  m.render(out, 320, 100);
  peak = 0;
  for (int16_t v : out)
    peak = std::max(peak, std::abs(static_cast<int>(v)));
  CHECK_EQ(peak, 0);
  m.stop_ring();
  CHECK(!m.ringing(100));

  // a sleep sound fades in; the sleep timer ends it
  std::vector<int16_t> dc(16000, 8000);
  auto data = big_array<int16_t>(dc.size());
  std::memcpy(data.get(), dc.data(), dc.size() * 2);
  m.play("brown", std::make_shared<PcmLoop>(data, dc.size()), 8, 1.0, 200);
  CHECK(m.playing());
  CHECK_EQ(m.sound_id(), std::string("brown"));
  CHECK(m.ends_at() && std::fabs(*m.ends_at() - 260) < 1e-6);
  for (int i = 0; i < 150; i++)  // 3 s: past the 2 s fade-in
    m.render(out, 320, 200 + i * 0.02);
  CHECK(std::abs(out[0] - 8000) < 10);
  m.set_duck_db(20);
  m.set_duck(true, 203);
  for (int i = 0; i < 20; i++)
    m.render(out, 320, 203 + i * 0.02);
  CHECK(std::abs(out[0] - 800) < 10);  // 20 dB down
  // hushed (a wake, a turn): silent within kHushS, then back over kUnhushS, still ducked
  m.set_hush(true);
  CHECK(m.hushed());
  for (int i = 0; i < 10; i++)  // 0.2 s
    m.render(out, 320, 203.4 + i * 0.02);
  CHECK_EQ(out[0], 0);
  CHECK(m.playing());  // hushed, not stopped
  m.set_hush(false);
  m.render(out, 320, 203.6);
  CHECK(std::abs(out[0]) < 100);  // on its way back: not at once
  for (int i = 0; i < 60; i++)  // 1.2 s
    m.render(out, 320, 203.62 + i * 0.02);
  CHECK(std::abs(out[0] - 800) < 10);
  // the same sound again only sets the sleep timer
  m.play("brown", nullptr, std::nullopt, std::nullopt, 204);
  CHECK(!m.ends_at());
  CHECK(m.playing());
  // stopped while hushed (a turn that said "stop the sound" and ended at once): it doesn't swell back in as the
  // hush ends (agy on #217: its 3 s fade-out had it back at -4 dB a second later)
  m.set_hush(true);
  for (int i = 0; i < 10; i++)
    m.render(out, 320, 205 + i * 0.02);
  m.stop();
  m.render(out, 320, 205.2);
  m.set_hush(false);
  int most = 0;
  for (int i = 0; i < 150; i++) {
    m.render(out, 320, 205.22 + i * 0.02);
    for (int16_t v : out)
      most = std::max(most, std::abs(static_cast<int>(v)));
  }
  CHECK_EQ(most, 0);
  CHECK(!m.playing());
  CHECK_EQ(m.sound_id(), std::string());

  // started in a turn (hushed, the mixer idle before): silent until the turn ends, then up with its fade-in
  Mixer q(16000, 1);
  q.set_hush(true);
  q.play("brown", std::make_shared<PcmLoop>(data, dc.size()), 8, std::nullopt, 300);
  most = 0;
  for (int i = 0; i < 150; i++) {  // 3 s
    q.render(out, 320, 300 + i * 0.02);
    for (int16_t v : out)
      most = std::max(most, std::abs(static_cast<int>(v)));
  }
  CHECK_EQ(most, 0);
  q.set_hush(false);
  for (int i = 0; i < 60; i++)
    q.render(out, 320, 303 + i * 0.02);
  CHECK(std::abs(out[0] - 8000) < 10);
  // stopped while still going silent: it fades with the hush and doesn't come back
  q.set_hush(true);
  q.render(out, 320, 304.2);
  q.render(out, 320, 304.22);  // 40 ms of the 150 ms hush
  q.stop();
  for (int i = 0; i < 15; i++)
    q.render(out, 320, 304.24 + i * 0.02);
  q.set_hush(false);
  most = 0;
  for (int i = 0; i < 75; i++) {
    q.render(out, 320, 304.6 + i * 0.02);
    for (int16_t v : out)
      most = std::max(most, std::abs(static_cast<int>(v)));
  }
  CHECK_EQ(most, 0);
  CHECK(!q.playing());
  // a turn with no sleep sound, its chime played (the mixer ran), leaves no hush behind: a sound started after it
  // has only its own fade-in
  q.set_hush(true);
  q.add_cue(Pcm(1600, 100), 1.0f);
  for (int i = 0; i < 20; i++)
    q.render(out, 320, 306 + i * 0.02);
  q.set_hush(false);
  q.play("brown", std::make_shared<PcmLoop>(data, dc.size()), 8, std::nullopt, 310);
  for (int i = 0; i < 25; i++)  // 0.5 s: a quarter of the 2 s fade-in
    q.render(out, 320, 310 + i * 0.02);
  CHECK(std::abs(out[319] - 2000) < 100);
  // stopped as the hush lifts (a stop from the page as the turn ends): it fades with the hush (a trace at most,
  // about -28 dB), and the hush is not left half way for the next sound
  for (int i = 0; i < 150; i++)
    q.render(out, 320, 310.5 + i * 0.02);
  q.set_hush(true);
  for (int i = 0; i < 10; i++)
    q.render(out, 320, 313.5 + i * 0.02);
  q.set_hush(false);
  q.render(out, 320, 313.7);
  q.stop();
  CHECK(!q.playing());
  for (int i = 0; i < 10; i++)
    q.render(out, 320, 313.72 + i * 0.02);
  CHECK_EQ(out[0], 0);
  q.play("brown", std::make_shared<PcmLoop>(data, dc.size()), 8, std::nullopt, 314);
  for (int i = 0; i < 25; i++)
    q.render(out, 320, 314 + i * 0.02);
  CHECK(std::abs(out[319] - 2000) < 100);
  // played, hushed and stopped before the audio task ran a frame: dropped, nothing left behind
  Mixer r(16000, 1);
  r.play("brown", std::make_shared<PcmLoop>(data, dc.size()), 8, std::nullopt, 400);
  r.set_hush(true);
  r.stop();
  CHECK(!r.playing() && !r.active(400));
  CHECK_EQ(r.sound_id(), std::string());  // the loop is dropped, not kept on an idle mixer
  // and a sound played in the same turn after it starts silent
  r.play("brown", std::make_shared<PcmLoop>(data, dc.size()), 8, std::nullopt, 401);
  int heard = 0;
  for (int i = 0; i < 50; i++) {
    r.render(out, 320, 401 + i * 0.02);
    for (int16_t v : out)
      heard = std::max(heard, std::abs(static_cast<int>(v)));
  }
  CHECK_EQ(heard, 0);
}

static void test_satellite() {
  std::vector<int16_t> beep(800, 1000);
  auto bundle = make_bundle({{"wake_soft", make_nsnd(beep, 16000, "wake_soft")},
                             {"pairing_code", make_nsnd(beep, 16000, "pairing_code")},
                             {"digit_1", make_nsnd(beep, 16000, "digit_1")}});
  Assets assets;
  assets.set(bundle.data(), bundle.size());
  Mixer mixer(16000, 2);
  FakeIO io;
  Satellite sat(io, mixer, assets);
  sat.set_fw("satellite1-test");
  sat.set_wake_words({"hey_jarvis", "okay_nabu"});

  CHECK(sat.led_state(0) == LedState::OFFLINE);
  sat.link_up(1000);
  auto hello = io.last("hello");
  CHECK_EQ(hello["proto"]["minor"].as<int>(), 10);
  CHECK(hello["caps"]["preroll"].as<bool>());
  CHECK(io.mic);  // the mic runs while linked and unmuted: the pre-roll ring needs it
  CHECK(hello["board"].isNull());  // no board set: not sent
  CHECK_EQ(hello["caps"]["wake_words"].size(), 3u);
  CHECK_EQ(std::string(hello["caps"]["wake_words"][2] | ""), std::string("push_to_talk"));
  CHECK_EQ(hello["caps"]["generated"].size(), 4u);
  CHECK(hello["caps"]["speaker"].as<bool>());
  CHECK(!hello["caps"]["display"].as<bool>());
  CHECK(io.sent.front().find("\"hello\"") != std::string::npos);  // hello comes first

  sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":2},"server_time":5000,"config":{"follow_up_s":5,)"
                  R"("duck_db":18,"max_turn_s":30,"min_wake_score":0.5,"wake_sound":{"sound":"soft","volume":6}},)"
                  R"("timers":[]})",
                  1000);
  CHECK_EQ(sat.server_offset(), 4000.0);
  CHECK_EQ(sat.config().wake_sound, std::string("soft"));
  CHECK(sat.led_state(1000) == LedState::IDLE);

  // idle mic audio goes into the ring, not the link
  std::vector<int16_t> idle(30000);
  for (size_t i = 0; i < idle.size(); i++)
    idle[i] = static_cast<int16_t>(i % 1000);
  sat.mic(idle.data(), idle.size());
  CHECK(io.frames.empty());

  // a wake: sent with the device's score and pre_ms, chimes once, the LEDs show it; the ring's last 1.5 s follows
  // as turn-0 frames (75 of 320 samples), oldest first
  CHECK(!mixer.hushed());
  sat.wake("Hey Jarvis", 1001);
  CHECK(mixer.hushed());  // the sleep sound goes silent from the wake (item 264)
  auto wake = io.last("wake");
  CHECK_EQ(wake["pre_ms"].as<int>(), 1500);
  CHECK(io.frames.empty());  // not from inside the wake: the main loop sends it, 5 frames (100 ms) a pass
  sat.pump_pre();
  CHECK_EQ(io.frames.size(), 5u);
  {
    // live audio that comes while the pre-roll is still going out queues behind it, in order
    std::vector<int16_t> during(320 * 2);
    for (size_t i = 0; i < during.size(); i++)
      during[i] = static_cast<int16_t>((30000 + i) % 1000);
    sat.mic(during.data(), during.size());
    CHECK_EQ(io.frames.size(), 5u);
    for (int i = 0; i < 20; i++)
      sat.pump_pre();
    CHECK_EQ(io.frames.size(), 77u);
    AudioFrame f;
    bool in_order = true;
    for (size_t k = 0; k < 77; k++) {
      CHECK(parse_frame(io.frames[k].data(), io.frames[k].size(), f));
      for (size_t i = 0; i < 320; i++)
        in_order = in_order && static_cast<int16_t>(f.pcm[2 * i] | (f.pcm[2 * i + 1] << 8)) ==
                                   static_cast<int16_t>((6000 + k * 320 + i) % 1000);
    }
    CHECK(in_order);
    io.frames.resize(75);
  }
  CHECK_EQ(io.frames.size(), 75u);
  CHECK_EQ(io.frames[0][1], 0);  // turn 0
  {
    AudioFrame f;
    CHECK(parse_frame(io.frames[0].data(), io.frames[0].size(), f));
    auto sample = [&f](size_t i) { return static_cast<int16_t>(f.pcm[2 * i] | (f.pcm[2 * i + 1] << 8)); };
    CHECK_EQ(sample(0), static_cast<int16_t>((30000 - 24000) % 1000));
    CHECK(parse_frame(io.frames[74].data(), io.frames[74].size(), f));
    CHECK_EQ(sample(319), static_cast<int16_t>(29999 % 1000));
    // every sample in order across the ring's wrap (sent in two pieces, no copy)
    bool in_order = true;
    for (size_t k = 0; k < 75; k++) {
      CHECK(parse_frame(io.frames[k].data(), io.frames[k].size(), f));
      for (size_t i = 0; i < 320; i++)
        in_order = in_order && sample(i) == static_cast<int16_t>((6000 + k * 320 + i) % 1000);
    }
    CHECK(in_order);
  }
  CHECK_EQ(io.big_allocs, 1);  // the ring, once, before the first hello
  std::vector<int16_t> live(320, 7);
  sat.mic(live.data(), live.size());  // live audio follows as turn 0 until turn_start
  CHECK_EQ(io.frames.size(), 76u);
  CHECK_EQ(io.frames[75][1], 0);
  io.frames.clear();
  CHECK_EQ(std::string(wake["word"] | ""), std::string("hey_jarvis"));
  CHECK(std::fabs(wake["score"].as<float>() - 0.9f) < 1e-6f);
  CHECK(mixer.cue_playing());
  CHECK(sat.led_state(1001) == LedState::WAKING);
  mixer.clear_cues();
  sat.wake("Hey Jarvis", 1001.5);
  CHECK(!mixer.cue_playing());  // once per wake
  CHECK_EQ(io.count("wake"), 2);
  CHECK(io.last("wake")["pre_ms"].isNull());  // no second pre-roll
  CHECK(io.frames.empty());

  // a turn: mic frames are 644 bytes with the turn number; speaker frames of another turn are dropped
  sat.handle_text(R"({"t":"turn_start","turn":3})", 1002);
  CHECK(mixer.hushed());  // and stays so through the turn
  CHECK(io.mic);
  CHECK(sat.led_state(1002) == LedState::LISTENING);
  std::vector<int16_t> mic(700, 5);
  sat.mic(mic.data(), mic.size());
  CHECK_EQ(io.frames.size(), 2u);
  CHECK_EQ(io.frames[0].size(), 644u);
  CHECK_EQ(io.frames[0][1], 3);
  CHECK_EQ(io.frames[1][2], 2);  // seq
  uint8_t spk[4 + 640] = {0x02, 4, 0, 0};
  sat.handle_audio(spk, sizeof(spk));
  CHECK_EQ(mixer.speech_pending_s(), 0.0);
  spk[1] = 3;
  sat.handle_audio(spk, sizeof(spk));
  CHECK(mixer.speech_pending_s() > 0.0);
  spk[1] = 0;  // turn 0 (a reminder) always plays
  sat.handle_audio(spk, sizeof(spk));
  CHECK(!sat.wants_stop_word(1003));  // listening: the words are the request, not a stop
  sat.handle_text(R"({"t":"thinking"})", 1003);
  CHECK(sat.led_state(1003) == LedState::THINKING);
  CHECK(sat.wants_stop_word(1003));  // before the reply starts, a "stop" cancels it too
  sat.handle_text(R"({"t":"speaking"})", 1003);
  CHECK(sat.led_state(1003) == LedState::SPEAKING);
  CHECK(sat.wants_stop_word(1003));
  CHECK(sat.wants_duck(1003));
  sat.handle_text(R"({"t":"stop_playback","turn":3})", 1003);
  CHECK_EQ(mixer.speech_pending_s(), 0.0);
  sat.handle_text(R"({"t":"turn_end","turn":2,"reason":"done"})", 1004);  // another turn's end
  CHECK(sat.turn_open());
  CHECK(mixer.hushed());
  sat.handle_text(R"({"t":"turn_end","turn":3,"reason":"done"})", 1004);
  CHECK(!sat.turn_open());
  CHECK(!mixer.hushed());  // back once the turn is over
  CHECK(io.mic);  // still on, for the ring
  io.frames.clear();
  sat.mic(mic.data(), mic.size());
  CHECK(io.frames.empty());  // idle again: into the ring

  // another device answers: the wake's audio stops at turn_reject and the ring starts again
  sat.mic(idle.data(), 8000);
  sat.wake("Hey Jarvis", 1005);
  // 700 + 8000 samples since the turn ended, less the spoken turn's 6400-sample tail (#142), at 16 per ms
  CHECK_EQ(io.last("wake")["pre_ms"].as<int>(), 143);
  sat.pump_pre();
  CHECK_EQ(io.frames.size(), 5u);
  CHECK(mixer.hushed());
  sat.handle_text(R"({"t":"turn_reject","reason":"other_device"})", 1005.1);
  CHECK(!mixer.hushed());  // another device took it
  io.frames.clear();
  sat.pump_pre();
  CHECK(io.frames.empty());  // the rest of the pre-roll is dropped with the turn_reject
  sat.mic(live.data(), live.size());
  CHECK(io.frames.empty());
  // and a wake the server never answers stops sending after kWakingS
  sat.wake("Hey Jarvis", 1006);
  CHECK(mixer.hushed());
  io.frames.clear();
  sat.tick(1006 + Satellite::kWakingS + 0.1);
  CHECK(!mixer.hushed());  // no turn_start came
  sat.mic(live.data(), live.size());
  CHECK(io.frames.empty());
  // a mute or a lost link while a wake waits for turn_start: the sleep sound comes back
  sat.wake("Hey Jarvis", 1006.5);
  CHECK(mixer.hushed());
  sat.set_mute(true, 1006.6);
  CHECK(!mixer.hushed());
  sat.set_mute(false, 1006.6);
  // muted: the mic is off and the ring is dropped
  sat.set_mute(true, 1007);
  CHECK(!io.mic);
  sat.set_mute(false, 1007);
  CHECK(io.mic);
  CHECK(sat.led_state(1004) == LedState::IDLE);

  // a turn_start before the pre-roll is all out: the rest goes first, still as turn 0, then the turn's own frames
  mixer.clear_cues();  // the last wake's chime has played (nothing renders here), and its tail goes by (#142)
  sat.mic(idle.data(), Satellite::kOwnVoiceTailSamples);
  sat.mic(idle.data(), idle.size());
  sat.wake("Hey Jarvis", 1008);
  io.frames.clear();
  sat.pump_pre();
  CHECK_EQ(io.frames.size(), 5u);
  sat.handle_text(R"({"t":"turn_start","turn":9})", 1008.2);
  CHECK_EQ(io.frames.size(), 5u);  // not all at once: still 5 frames a loop
  sat.mic(live.data(), live.size());  // queues behind the rest, sent as turn 0 too
  CHECK_EQ(io.frames.size(), 5u);
  for (int i = 0; i < 20; i++)
    sat.pump_pre();
  CHECK_EQ(io.frames.size(), 76u);
  CHECK_EQ(io.frames[75][1], 0);
  sat.mic(live.data(), live.size());  // now the turn's own frames, numbered from 1
  CHECK_EQ(io.frames.size(), 77u);
  CHECK_EQ(io.frames[76][1], 9);
  CHECK_EQ(io.frames[76][2], 1);
  sat.handle_text(R"({"t":"turn_end","turn":9,"reason":"done"})", 1008.5);
  io.frames.clear();
  sat.pump_pre();
  CHECK(io.frames.empty());

  // the Action button: push to talk, then cancel the open turn
  sat.action_press(1010);
  CHECK_EQ(std::string(io.last("wake")["word"] | ""), std::string("push_to_talk"));
  CHECK_EQ(io.last("wake")["score"].as<float>(), 1.0f);
  sat.handle_text(R"({"t":"turn_start","turn":4})", 1010);
  sat.action_press(1011);
  auto te = io.last("turn_end");
  CHECK_EQ(te["turn"].as<int>(), 4);
  CHECK_EQ(std::string(te["reason"] | ""), std::string("cancelled"));
  CHECK_EQ(std::string(te["by"] | ""), std::string("button"));  // 1.14: what ended it, for the server's log
  CHECK(!sat.turn_open());
  // the stop word while a reply plays (a typed turn's, opened by the server) ends it too, and says so
  sat.handle_text(R"({"t":"turn_start","turn":5})", 1012);
  sat.handle_text(R"({"t":"speaking"})", 1012);
  CHECK(sat.wants_stop_word(1012));
  sat.wake("Stop", 1013);
  te = io.last("turn_end");
  CHECK_EQ(te["turn"].as<int>(), 5);
  CHECK_EQ(std::string(te["reason"] | ""), std::string("cancelled"));
  CHECK_EQ(std::string(te["by"] | ""), std::string("stop_word"));
  CHECK(!sat.turn_open());
  // and while it thinks, before the reply's first audio (Dec 26 2026: such a "stop" went unheard)
  sat.handle_text(R"({"t":"turn_start","turn":6})", 1014);
  sat.handle_text(R"({"t":"thinking"})", 1014);
  CHECK(sat.wants_stop_word(1014));
  sat.wake("Stop", 1014.5);
  te = io.last("turn_end");
  CHECK_EQ(te["turn"].as<int>(), 6);
  CHECK_EQ(std::string(te["by"] | ""), std::string("stop_word"));
  CHECK(!sat.turn_open());

  // timers ring on the device from ends_at (server clock), even offline
  sat.handle_text(R"({"t":"timers","list":[{"id":"t1","kind":"timer","name":"pasta timer","duration_s":60,)"
                  R"("ends_at":5030,"ringing":false},{"id":"a1","kind":"alarm","name":"8 AM alarm","duration_s":0,)"
                  R"("ends_at":9000,"ringing":false}]})",
                  1020);
  CHECK(sat.timer_active(1020));
  LedTimer lt = sat.first_timer(1020);
  CHECK_EQ(lt.seconds_left, 10u);
  CHECK_EQ(lt.total_seconds, 60u);
  sat.tick(1029);
  CHECK(!sat.ringing(1029));
  sat.wake("Hey Jarvis", 1029.5);
  CHECK(mixer.hushed());
  sat.link_down(1030);
  CHECK(!mixer.hushed());  // the wake that was waiting went with the link
  sat.tick(1030);
  CHECK(sat.ringing(1030));
  CHECK(sat.led_state(1030) == LedState::RINGING);  // offline, the ring still shows
  // the button stops it here; the server hears about it after welcome
  sat.action_press(1031);
  CHECK(!sat.ringing(1031));
  io.sent.clear();
  sat.link_up(1040);
  sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":2},"server_time":5040,"config":{},"timers":[)"
                  R"({"id":"t1","kind":"timer","name":"pasta timer","duration_s":60,"ends_at":5030,"ringing":true}]})",
                  1040);
  auto stop = io.last("timer.stop");
  CHECK_EQ(stop["ids"].size(), 1u);
  CHECK_EQ(std::string(stop["ids"][0] | ""), std::string("t1"));
  sat.tick(1041);
  CHECK(!sat.ringing(1041));  // silenced stays silenced
  CHECK_EQ(sat.config().wake_sound, std::string("off"));  // no wake_sound: a server before 1.2

  // a ring the server stops elsewhere stops here too; the stop word stops a ring
  sat.handle_text(R"({"t":"timers","list":[{"id":"t2","kind":"timer","name":"tea","duration_s":5,"ends_at":5045,)"
                  R"("ringing":false}]})",
                  1041);
  sat.tick(1046);
  CHECK(sat.ringing(1046));
  CHECK_EQ(io.count("timer.rang"), 1);
  sat.handle_text(R"({"t":"timers","list":[]})", 1047);
  CHECK(!sat.ringing(1047));
  sat.handle_text(R"({"t":"timers","list":[{"id":"t3","kind":"alarm","name":"alarm","duration_s":0,"ends_at":5050,)"
                  R"("ringing":false}]})",
                  1048);
  sat.tick(1051);
  CHECK(sat.ringing(1051));
  CHECK(sat.wants_stop_word(1051));
  sat.wake("Stop", 1052);
  CHECK(!sat.ringing(1052));
  CHECK_EQ(std::string(io.last("timer.stop")["ids"][0] | ""), std::string("t3"));
  // snooze while an alarm rings
  sat.handle_text(R"({"t":"timers","list":[{"id":"t4","kind":"alarm","name":"alarm","duration_s":0,"ends_at":5055,)"
                  R"("ringing":false}]})",
                  1053);
  sat.tick(1056);
  sat.snooze(1057);
  CHECK(!sat.ringing(1057));
  CHECK_EQ(io.count("timer.snooze"), 1);

  // mute: reported, wakes ignored, the LEDs show it
  sat.set_mute(true, 1060);
  CHECK(io.last("mute")["state"].as<bool>());
  const int wakes = io.count("wake");
  sat.wake("hey_jarvis", 1061);
  CHECK_EQ(io.count("wake"), wakes);
  CHECK(sat.led_state(1061) == LedState::MUTED);
  sat.set_mute(false, 1062);

  // sleep sounds: a generated one is made off the main loop, then plays and is reported
  sat.handle_text(R"({"t":"sound.play","sound":"brown","volume":4,"minutes":30})", 1070);
  CHECK_EQ(io.generates.size(), 1u);
  size_t gn = 0;
  auto pcm = render_recipe(*recipe_for("brown"), 5.0f, 16000, gn);
  sat.sound_generated("brown", pcm, gn, 1071);
  CHECK(mixer.playing());
  auto st = io.last("sound.state");
  CHECK_EQ(std::string(st["sound"] | ""), std::string("brown"));
  CHECK_EQ(st["volume"].as<int>(), 4);
  CHECK(std::fabs(st["ends_at"].as<double>() - (1071 + 1800 + 4000)) < 1.0);
  sat.handle_text(R"({"t":"sound.volume","level":2})", 1072);
  CHECK_EQ(io.last("sound.state")["volume"].as<int>(), 2);
  // a fetched one: checked, kept, listed in hello, played
  sat.handle_text(R"({"t":"sound.fetch","id":"rain","url":"https://h:8766/sounds/rain.nsnd","size":1,)"
                  R"("hash":"abcd","then_play":{"sound":"rain","volume":5}})",
                  1073);
  CHECK_EQ(io.fetches.size(), 1u);
  std::vector<int16_t> tone(5000, 3000);
  auto blob = make_nsnd(tone, 24000, "rain");
  auto shared = std::shared_ptr<uint8_t>(new uint8_t[blob.size()], std::default_delete<uint8_t[]>());
  std::memcpy(shared.get(), blob.data(), blob.size());
  sat.sound_fetched("rain", shared, blob.size(), 1074);
  CHECK(io.last("sound.fetched")["ok"].as<bool>());
  CHECK_EQ(std::string(io.last("sound.state")["sound"] | ""), std::string("rain"));
  sat.link_up(1075);
  CHECK_EQ(std::string(io.last("hello")["caps"]["sounds"][0]["id"] | ""), std::string("rain"));
  CHECK_EQ(std::string(io.last("hello")["caps"]["sounds"][0]["hash"] | "").size(), 16u);
  sat.handle_text(R"({"t":"sound.stop"})", 1076);
  CHECK(!mixer.playing());
  sat.sound_fetched("junk", nullptr, 0, 1077);
  CHECK(!io.last("sound.fetched")["ok"].as<bool>());

  // a turn_error shows for 2 s; a wake with no link shows it too
  sat.handle_text(R"({"t":"turn_error","reason":"brain"})", 1080);
  CHECK(sat.led_state(1080) == LedState::ERROR);
  sat.tick(1083);
  CHECK(sat.led_state(1083) == LedState::IDLE);
  sat.handle_text(R"({"t":"ping"})", 1084);
  CHECK_EQ(io.count("pong"), 1);

  // the pairing code is said: the phrase, then a digit per clip
  mixer.clear_cues();
  sat.say_code("11");
  CHECK(mixer.cue_playing());
  sat.set_pairing(true);
  CHECK(sat.led_state(1090) == LedState::PAIRING);
  sat.set_pairing(false);
  mixer.clear_cues();

  // the PSRAM budget: before a download that wouldn't fit, the least recently played sounds go (never the one
  // playing) and the server is told; one bigger than the budget isn't fetched at all
  sat.sound_fetched("ocean", shared, blob.size(), 1091);
  sat.handle_text(R"({"t":"sound.play","sound":"rain"})", 1092);
  CHECK_EQ(mixer.sound_id(), std::string("rain"));
  const size_t fetches = io.fetches.size();
  const std::string big = std::to_string(Satellite::kHeldBudget - blob.size());
  sat.handle_text(R"({"t":"sound.fetch","id":"waves","url":"https://h:8766/sounds/waves.nsnd","hash":"ab","size":)" +
                      big + "}",
                  1093);
  CHECK_EQ(io.fetches.size(), fetches + 1);
  auto dropped = io.last("sound.dropped");
  CHECK_EQ(dropped["ids"].size(), 1u);
  CHECK_EQ(std::string(dropped["ids"][0] | ""), std::string("ocean"));
  const int drops = io.count("sound.dropped");
  sat.handle_text(R"({"t":"sound.fetch","id":"huge","url":"https://h:8766/sounds/huge.nsnd","hash":"ab","size":)" +
                      std::to_string(Satellite::kHeldBudget + 1) + "}",
                  1094);
  CHECK_EQ(io.fetches.size(), fetches + 1);
  CHECK(!io.last("sound.fetched")["ok"].as<bool>());
  CHECK_EQ(io.count("sound.dropped"), drops);
  sat.handle_text(R"({"t":"sound.stop"})", 1095);

  // a ring nobody stops (offline) ends after 5 minutes, and so do its LEDs, ducking and stop word
  sat.link_down(1100);
  sat.handle_text(R"({"t":"timers","list":[{"id":"t9","kind":"timer","name":"eggs","duration_s":5,"ends_at":5101,)"
                  R"("ringing":false}]})",
                  1100);
  sat.tick(1102);
  CHECK(sat.ringing(1102));
  CHECK(sat.led_state(1102) == LedState::RINGING);
  const uint32_t rev = sat.revision();
  sat.tick(1101 + MixerConst::kRingMaxS + 1);
  CHECK(!sat.ringing(1101 + MixerConst::kRingMaxS + 1));
  CHECK(!sat.wants_stop_word(1101 + MixerConst::kRingMaxS + 1));
  CHECK(sat.revision() != rev);
}

// The hellos the firmware sends, as files the server's tests (tests/test_satellite1.py) replay against the real
// server: run.sh --write-fixtures rewrites them after a deliberate change.
static std::string read_file(const std::string &path) {
  std::string out;
  if (FILE *f = std::fopen(path.c_str(), "rb")) {
    char buf[4096];
    size_t n;
    while ((n = std::fread(buf, 1, sizeof(buf), f)) > 0)
      out.append(buf, n);
    std::fclose(f);
  }
  while (!out.empty() && (out.back() == '\n' || out.back() == '\r'))
    out.pop_back();
  return out;
}

static void check_fixture(const char *name, const std::string &got) {
  const std::string path = std::string(HS_FIXTURES) + "/" + name;
  if (std::getenv("HS_WRITE_FIXTURES") != nullptr) {
    FILE *f = std::fopen(path.c_str(), "wb");
    CHECK(f != nullptr);
    if (f != nullptr) {
      std::fputs((got + "\n").c_str(), f);
      std::fclose(f);
    }
    return;
  }
  CHECK_EQ(read_file(path), got);
}

// A board that reports its health (homespeak.cpp's diag), fixed values.
struct DiagIO : FakeIO {
  bool diag(DeviceDiag &out) override {
    out.rssi = -61;
    out.bssid = "02:00:00:00:00:01";
    out.channel = 36;
    out.reset = "software";
    out.uptime_s = 42;
    out.heap_free = 61000;
    out.heap_min = 48000;
    out.psram_free = 4200000;
    out.wifi_drops = 1;
    out.heap_largest = heap_largest;
    return true;
  }
  uint32_t heap_largest = 0;  // 0: the board doesn't say (no heap_largest)
};

// A sound the worker already hashed and CRC-checked (#137): the loop takes its SHA-256 as given and doesn't go over
// the blob again; without that (an older caller) the CRC is checked on the loop as before.
static void test_sound_checked_on_the_worker() {
  Assets assets;
  Mixer mixer(16000, 2);
  FakeIO io;
  Satellite sat(io, mixer, assets);
  sat.set_fw("satellite1-test");
  sat.link_up(1000);
  std::vector<int16_t> tone(5000, 3000);
  auto blob = make_nsnd(tone, 24000, "surf");
  auto bad = std::shared_ptr<uint8_t>(new uint8_t[blob.size()], std::default_delete<uint8_t[]>());
  std::memcpy(bad.get(), blob.data(), blob.size());
  bad.get()[blob.size() - 1] ^= 0xFF;  // a CRC the loop would reject: proof it isn't checked again there
  const std::string sha(64, 'c');
  sat.sound_fetched("surf", bad, blob.size(), 1001, sha, true);
  CHECK(io.last("sound.fetched")["ok"].as<bool>());
  sat.link_up(1002);
  auto hello = io.last("hello");
  bool listed = false;
  JsonArrayConst held = hello["caps"]["sounds"].as<JsonArrayConst>();
  for (size_t k = 0; k < held.size(); k++)
    listed = listed ||
             (std::string(held[k]["id"] | "") == "surf" && std::string(held[k]["hash"] | "") == sha.substr(0, 16));
  CHECK(listed);
  sat.sound_fetched("surf2", bad, blob.size(), 1003);
  CHECK(!io.last("sound.fetched")["ok"].as<bool>());
}

// A server that goes away and comes back, again and again (Ryan, Dec 22: a server restart must never make a device
// reboot or lose its state): 300 link drops and relinks, during playback, in an open turn and mid pre-roll, with an
// alarm set. After each drop: the turn is closed, nothing more goes out, and the ring (pre-roll) is dropped. The
// alarm, the clock and the held sound survive, the sound keeps playing, and each relink says hello again with them.
// Under ASan, so a use-after-free or a leak in any of it fails the run.
static void test_link_soak() {
  Assets assets;
  Mixer mixer(16000, 2);
  FakeIO io;
  Satellite sat(io, mixer, assets);
  sat.set_fw("satellite1-test");
  sat.set_wake_words({"hey_jarvis"});
  double t = 1000;
  sat.link_up(t);
  sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":8},"server_time":5000,"config":{},"timers":[]})", t);
  sat.handle_text(R"({"t":"timers","list":[{"id":"a1","kind":"alarm","name":"7 AM alarm","duration_s":0,)"
                  R"("ends_at":90000,"ringing":false}]})",
                  t);
  std::vector<int16_t> tone(16000, 2000);
  auto blob = make_nsnd(tone, 16000, "ocean");
  auto shared = std::shared_ptr<uint8_t>(new uint8_t[blob.size()], std::default_delete<uint8_t[]>());
  std::memcpy(shared.get(), blob.data(), blob.size());
  sat.sound_fetched("ocean", shared, blob.size(), t);
  sat.handle_text(R"({"t":"sound.play","sound":"ocean","volume":4})", t);
  CHECK(mixer.playing());
  std::vector<int16_t> mic(320 * 3, 100);
  std::vector<int16_t> idle(30000, 50);
  int closed_turns = 0, quiet_after_drop = 0, hellos_ok = 0;
  for (int i = 0; i < 300; i++) {
    t += 7.0;
    const int kind = i % 3;
    sat.mic(idle.data(), idle.size());  // the pre-roll ring, full
    if (kind >= 1) {
      sat.wake("Hey Jarvis", t);  // a wake: its pre-roll starts going out
      sat.pump_pre();
    }
    if (kind == 2) {  // and a turn opens, with audio flowing
      sat.handle_text(R"({"t":"turn_start","turn":)" + std::to_string(1 + i % 200) + "}", t + 0.2);
      for (int k = 0; k < 20; k++)
        sat.pump_pre();
      sat.mic(mic.data(), mic.size());
      CHECK(sat.turn_open());
    }
    sat.link_down(t + 0.5);  // the server goes away (a restart, a deploy, a half-open link timing out)
    closed_turns += !sat.turn_open();
    io.frames.clear();
    sat.pump_pre();
    sat.mic(mic.data(), mic.size());
    sat.tick(t + 1.0);
    quiet_after_drop += io.frames.empty();
    CHECK(mixer.playing());          // the sleep sound plays on
    CHECK(sat.timer_active(t + 1));  // the alarm is still set, from the clock it had
    CHECK(sat.clock_known());
    io.sent.clear();
    sat.link_up(t + 3.0);  // back
    auto hello = io.last("hello");
    JsonArrayConst sounds = hello["caps"]["sounds"].as<JsonArrayConst>();
    hellos_ok += sounds.size() == 1 && std::string(sounds[0]["id"] | "") == "ocean";
    sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":8},"server_time":)" + std::to_string(5000 + t - 1000) +
                        R"(,"config":{},"timers":[{"id":"a1","kind":"alarm","name":"7 AM alarm","duration_s":0,)"
                        R"("ends_at":90000,"ringing":false}]})",
                    t + 3.1);
  }
  CHECK_EQ(closed_turns, 300);
  CHECK_EQ(quiet_after_drop, 300);
  CHECK_EQ(hellos_ok, 300);
  CHECK(mixer.playing());
  CHECK(sat.timer_active(t + 5));
}

// A board without PSRAM for the 48 KB ring: no pre-roll, never an abort. The mic opens at turn_start (as before 1.4).
static void test_satellite_without_psram() {
  Assets assets;
  Mixer mixer(16000, 2);
  FakeIO io;
  io.no_psram = true;
  Satellite sat(io, mixer, assets);
  sat.set_fw("satellite1-test");
  sat.set_wake_words({"hey_jarvis"});
  sat.link_up(1000);
  CHECK(!sat.has_preroll());
  CHECK(io.last("hello")["caps"]["preroll"].isNull());
  CHECK(!io.logs.empty() && io.logs.back().find("pre-roll off") != std::string::npos);
  CHECK(!io.mic);
  std::vector<int16_t> idle(30000, 3);
  sat.mic(idle.data(), idle.size());  // a frame that slips through before the mic stops: dropped
  sat.wake("Hey Jarvis", 1001);
  CHECK(io.last("wake")["pre_ms"].isNull());
  CHECK(io.frames.empty());
  sat.handle_text(R"({"t":"turn_start","turn":2})", 1002);
  CHECK(io.mic);
  std::vector<int16_t> mic(640, 5);
  sat.mic(mic.data(), mic.size());
  CHECK_EQ(io.frames.size(), 2u);
  CHECK_EQ(io.frames[0][1], 2);
  sat.handle_text(R"({"t":"turn_end","turn":2,"reason":"done"})", 1003);
  CHECK(!io.mic);
  sat.link_down(1004);
  sat.link_up(1005);
  CHECK_EQ(io.big_allocs, 1);  // tried once, not at every link
}

// The device's own voice is not kept for the next wake's pre-roll (#142): while reply speech or a cue plays with no
// turn open, and kOwnVoiceTailSamples after, the ring starts again. A sleep sound doesn't stop it.
static void test_preroll_skips_own_voice() {
  Assets assets;
  Mixer mixer(16000, 2);
  FakeIO io;
  Satellite sat(io, mixer, assets);
  sat.set_fw("satellite1-test");
  sat.set_wake_words({"hey_jarvis"});
  sat.link_up(1000);
  sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":8},"server_time":1000})", 1000);
  CHECK(sat.has_preroll());
  std::vector<int16_t> room(8000, 3);
  sat.mic(room.data(), room.size());
  sat.wake("Hey Jarvis", 1001);
  CHECK_EQ(io.last("wake")["pre_ms"].as<int>(), 500);  // the room as before: 8000 samples
  sat.handle_text(R"({"t":"turn_reject","reason":"other_device"})", 1001.1);

  // an announcement (turn 0 speech) while idle: the mic during it is not kept, nor the tail after it
  sat.mic(room.data(), room.size());
  uint8_t spk[4 + 640] = {0x02, 0, 0, 0};
  sat.handle_audio(spk, sizeof(spk));
  CHECK(mixer.speech_pending_s() > 0.0);
  sat.mic(room.data(), 1600);
  sat.wake("Hey Jarvis", 1002);
  CHECK_EQ(io.last("wake")["pre_ms"].as<int>(), 0);  // the room before it went too: the ring starts again
  sat.handle_text(R"({"t":"turn_reject","reason":"other_device"})", 1002.1);
  std::vector<int16_t> out(320);
  mixer.render(out.data(), out.size(), 1002.2);  // the speech has played
  CHECK_EQ(mixer.speech_pending_s(), 0.0);
  sat.mic(room.data(), 4000);  // inside the tail
  sat.wake("Hey Jarvis", 1003);
  CHECK_EQ(io.last("wake")["pre_ms"].as<int>(), 0);
  sat.handle_text(R"({"t":"turn_reject","reason":"other_device"})", 1003.1);
  sat.mic(room.data(), 4000);  // 2400 more of the tail, then 1600 kept
  sat.wake("Hey Jarvis", 1004);
  CHECK_EQ(io.last("wake")["pre_ms"].as<int>(), 100);
  sat.handle_text(R"({"t":"turn_reject","reason":"other_device"})", 1004.1);

  // a turn that spoke and ended with nothing left in the mixer: its tail may still be in the board's buffers
  sat.handle_text(R"({"t":"turn_start","turn":4})", 1004.2);
  sat.handle_text(R"({"t":"speaking"})", 1004.3);
  sat.handle_text(R"({"t":"turn_end","turn":4,"reason":"done"})", 1004.4);
  CHECK_EQ(mixer.speech_pending_s(), 0.0);
  sat.mic(room.data(), 8000);  // 6400 of tail, then 1600 kept
  sat.wake("Hey Jarvis", 1004.5);
  CHECK_EQ(io.last("wake")["pre_ms"].as<int>(), 100);
  sat.handle_text(R"({"t":"turn_reject","reason":"other_device"})", 1004.6);

  // a sleep sound playing doesn't stop the ring
  sat.handle_text(R"({"t":"sound.play","sound":"brown"})", 1005);
  sat.tick(1005);
  sat.mic(room.data(), room.size());
  sat.wake("Hey Jarvis", 1006);
  CHECK_EQ(io.last("wake")["pre_ms"].as<int>(), 500);
}

// Alerts and the doorbell on the LED ring (protocol 1.7, #95).
static void test_ring_alerts_and_doorbell() {
  std::vector<int16_t> beep(800, 1000);
  auto bundle = make_bundle({{"wake_bell", make_nsnd(beep, 16000, "wake_bell")}});
  Assets assets;
  assets.set(bundle.data(), bundle.size());
  Mixer mixer(16000, 2);
  FakeIO io;
  Satellite sat(io, mixer, assets);
  sat.link_up(1000);
  CHECK(io.last("hello")["caps"]["notices"].as<bool>());
  sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":7},"server_time":5000,"config":{},"timers":[]})",
                  1000);
  // info and normal alerts show nothing; an urgent one glows until it goes
  sat.handle_text(R"({"t":"notice","id":"i1","severity":"info","title":"Laundry"})", 1001);
  sat.handle_text(R"({"t":"notice","id":"n1","severity":"normal","title":"Garage"})", 1001);
  CHECK(sat.led_state(1001) == LedState::IDLE);
  sat.handle_text(R"({"t":"notice","id":"u1","severity":"urgent","title":"Wind","expires_at":5100})", 1002);
  CHECK(sat.led_state(1002) == LedState::ALERT);
  CHECK_EQ(sat.urgent_alert(1002), std::string("u1"));
  CHECK(sat.led_state(1100) == LedState::IDLE);  // expired (server 5100)
  sat.handle_text(R"({"t":"notice.close","id":"u1"})", 1002);
  sat.handle_text(R"({"t":"notice","id":"u2","severity":"urgent","title":"Flood"})", 1003);
  sat.handle_text(R"({"t":"notice.close","id":"u2"})", 1004);
  CHECK(sat.led_state(1004) == LedState::IDLE);  // acknowledged elsewhere
  // the button acknowledges it, before push to talk
  sat.handle_text(R"({"t":"notice","id":"u3","severity":"urgent","title":"Flood"})", 1005);
  io.sent.clear();
  sat.action_press(1006);
  CHECK_EQ(std::string(io.last("notice.ack")["id"] | ""), std::string("u3"));
  CHECK(io.last("wake").isNull());
  CHECK(sat.led_state(1006) == LedState::IDLE);
  sat.action_press(1007);  // nothing up now: talk
  CHECK_EQ(std::string(io.last("wake")["word"] | ""), std::string("push_to_talk"));
  sat.handle_text(R"({"t":"turn_end","reason":"cancelled"})", 1007);
  // a reconnect: the server sends again what is up, so the old ones go
  sat.handle_text(R"({"t":"notice","id":"u4","severity":"urgent","title":"Flood"})", 1008);
  sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":7},"server_time":5010,"config":{},"timers":[]})",
                  1010);
  CHECK(sat.led_state(1010) == LedState::IDLE);
  // a pile of normal and info alerts never pushes an urgent one out
  sat.handle_text(R"({"t":"notice","id":"u9","severity":"urgent","title":"Flood"})", 1011);
  for (int i = 0; i < 40; i++)
    sat.handle_text(R"({"t":"notice","id":"n)" + std::to_string(i) + R"(","severity":"info","title":"x"})", 1011);
  CHECK_EQ(sat.urgent_alert(1011), std::string("u9"));
  sat.handle_text(R"({"t":"notice.close","id":"u9"})", 1011);
  // the doorbell: a chime and one sweep, then back
  sat.handle_text(R"({"t":"doorbell"})", 1020);
  CHECK(sat.led_state(1020) == LedState::DOORBELL);
  CHECK(mixer.cue_playing());
  CHECK(sat.led_state(1023) == LedState::IDLE);
  // a ring is above the alert
  sat.handle_text(R"({"t":"notice","id":"u5","severity":"urgent","title":"Flood"})", 1030);
  sat.handle_text(R"({"t":"timers","list":[{"id":"t1","kind":"timer","name":"tea","duration_s":5,"ends_at":6000,)"
                  R"("ringing":true}]})", 1030);
  sat.tick(1031);
  CHECK(sat.led_state(1031) == LedState::RINGING);
  sat.action_press(1032);  // stops the ring first
  CHECK(sat.led_state(1032) == LedState::ALERT);
}

// The wake word over a ring holds it so the command after it reaches the ring (#90, the bench run of Dec 28: the
// wake word stopped the ring at once, so "add a minute" and "snooze" never did anything).
static void test_wake_over_a_ring() {
  Assets assets;
  Mixer mixer(16000, 2);
  FakeIO io;
  Satellite sat(io, mixer, assets);
  sat.link_up(1000);
  sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":7},"server_time":5000,"config":{},"timers":[]})",
                  1000);
  const char *ring = R"({"t":"timers","list":[{"id":"k","kind":"timer","name":"kettle timer","duration_s":120,)"
                     R"("ends_at":5005,"ringing":true}]})";
  sat.handle_text(ring, 1005);
  sat.tick(1006);
  CHECK(sat.ringing(1006));
  CHECK(!mixer.ring_held());
  // no alert turn open: the wake starts a turn as any wake does, and holds the ring meanwhile
  io.sent.clear();
  sat.wake("hey_jarvis", 1007);
  CHECK_EQ(io.count("timer.stop"), 0);
  CHECK_EQ(std::string(io.last("wake")["word"] | ""), std::string("hey_jarvis"));
  CHECK(sat.ringing(1007));
  CHECK(mixer.ring_held());
  sat.handle_text(R"({"t":"turn_start","turn":4})", 1007.5);
  CHECK(mixer.ring_held());  // the turn holds it now
  sat.tick(1011);            // past kWakingS: still held while the turn listens
  CHECK(mixer.ring_held());
  sat.handle_text(R"({"t":"turn_end","turn":4})", 1012);
  CHECK(!mixer.ring_held());  // nothing came of it: it sounds again
  CHECK(sat.ringing(1012));
  // a wake no turn_start follows: the ring sounds again after kWakingS
  sat.wake("hey_jarvis", 1013);
  CHECK(mixer.ring_held());
  sat.tick(1016.5);
  CHECK(!mixer.ring_held());
  CHECK(sat.ringing(1016.5));
  // turn_reject (another device answered): it sounds again at once
  sat.wake("hey_jarvis", 1017);
  sat.handle_text(R"({"t":"turn_reject","reason":"other_device"})", 1017.2);
  CHECK(!mixer.ring_held());

  // the alert turn waiting for "stop": the wake holds the ring, sends no wake of its own (the turn hears it)
  sat.handle_text(R"({"t":"turn_start","turn":5,"alert":true})", 1018);
  sat.handle_text(R"({"t":"alert"})", 1018.5);
  CHECK(!mixer.ring_held());  // rings while the alert turn waits
  io.sent.clear();
  sat.wake("hey_jarvis", 1019);
  CHECK_EQ(io.count("wake"), 0);
  CHECK_EQ(io.count("timer.stop"), 0);
  CHECK_EQ(io.count("turn_end"), 0);
  CHECK(sat.ringing(1019));
  CHECK(mixer.ring_held());
  sat.handle_text(R"({"t":"listening"})", 1019.3);  // the server heard speech
  sat.tick(1023);
  CHECK(mixer.ring_held());
  sat.handle_text(R"({"t":"alert"})", 1024);  // it wasn't for the ring: waiting again
  CHECK(!mixer.ring_held());
  // the wake with nothing said after it: the ring sounds again after kWakingS
  sat.wake("hey_jarvis", 1025);
  CHECK(mixer.ring_held());
  sat.tick(1028.5);
  CHECK(!mixer.ring_held());
  // the server back to waiting ("alert") before kWakingS: it sounds again at once
  sat.wake("hey_jarvis", 1028.6);
  sat.handle_text(R"({"t":"listening"})", 1028.7);
  sat.handle_text(R"({"t":"alert"})", 1028.9);
  CHECK(!mixer.ring_held());
  // the server adds a minute ("add a minute"): a new timer of the same name runs, the ring stops
  sat.handle_text(R"({"t":"timers","list":[{"id":"k2","kind":"timer","name":"kettle timer","duration_s":120,)"
                  R"("ends_at":5090,"ringing":false}]})", 1029);
  CHECK(!sat.ringing(1029));
  sat.handle_text(R"({"t":"turn_end","turn":5})", 1029.5);
  CHECK(sat.led_state(1029.6) != LedState::WAKING);  // the wake's window went with the turn

  // a ring while a normal turn is open (held by it): the wake word leaves it to that turn, never stops it
  sat.handle_text(ring, 1029.7);
  sat.tick(1029.8);
  sat.wake("hey_jarvis", 1029.9);  // no alert turn: a turn of its own
  sat.handle_text(R"({"t":"turn_start","turn":6})", 1030);
  sat.handle_text(R"({"t":"speaking"})", 1030.1);
  io.sent.clear();
  sat.wake("hey_jarvis", 1030.2);
  CHECK_EQ(io.count("timer.stop"), 0);
  CHECK(sat.ringing(1030.2));
  CHECK(mixer.ring_held());
  sat.handle_text(R"({"t":"timers","list":[]})", 1030.3);  // the turn stopped it ("stop")
  sat.handle_text(R"({"t":"turn_end","turn":6})", 1030.4);

  // the stop word still stops a ring at once
  io.sent.clear();
  sat.handle_text(ring, 1031);
  sat.tick(1031.5);
  CHECK(sat.ringing(1031.5));
  sat.wake("stop", 1032);
  CHECK(!sat.ringing(1032));
  CHECK_EQ(io.count("timer.stop"), 1);

  // offline: no server to hear a command, so the wake word stops the ring as before
  sat.handle_text(R"({"t":"timers","list":[{"id":"e","kind":"timer","name":"egg timer","duration_s":60,)"
                  R"("ends_at":5035,"ringing":false}]})", 1033);
  sat.link_down(1034);
  sat.tick(1036);
  CHECK(sat.ringing(1036));
  sat.wake("hey_jarvis", 1037);
  CHECK(!sat.ringing(1037));
}

static void test_hello_diag() {
  Assets assets;
  Mixer mixer(16000, 4);
  {
    FakeIO io;  // no health from the board: no diag
    Satellite sat(io, mixer, assets);
    sat.link_up(1000);
    auto h = io.last("hello");
    CHECK(h["diag"].isNull());
    CHECK_EQ(h["caps"]["playout_s"].as<double>(), 4.0);  // the reply audio it can hold
  }
  DiagIO io;
  Satellite sat(io, mixer, assets);
  sat.link_up(1000);
  auto h = io.last("hello");
  CHECK_EQ(h["diag"]["rssi"].as<int>(), -61);
  CHECK_EQ(std::string(h["diag"]["bssid"] | ""), std::string("02:00:00:00:00:01"));
  CHECK_EQ(h["diag"]["channel"].as<int>(), 36);
  CHECK_EQ(std::string(h["diag"]["reset"] | ""), std::string("software"));
  CHECK_EQ(h["diag"]["uptime_s"].as<int>(), 42);
  CHECK_EQ(h["diag"]["heap_free"].as<int>(), 61000);
  CHECK_EQ(h["diag"]["heap_min"].as<int>(), 48000);
  CHECK(h["diag"]["heap_largest"].isNull());  // the board didn't say
  CHECK_EQ(h["diag"]["psram_free"].as<int>(), 4200000);
  CHECK_EQ(h["diag"]["wifi_drops"].as<int>(), 1);
  CHECK_EQ(h["diag"]["links"].as<int>(), 1);
  sat.link_down(1010);
  sat.link_up(1020);
  CHECK_EQ(io.last("hello")["diag"]["links"].as<int>(), 2);  // a reconnect: the link came up twice since boot
}

// The `diag` message (1.10, #166): the health every kDiagS while linked, and kDiagAfterS after a sleep sound starts
// or a download ends, so the server's log shows where internal RAM goes.
static void test_diag_message() {
  Assets assets;
  {
    FakeIO io;  // no health from the board: no diag, ever
    Mixer mixer(16000, 4);
    Satellite sat(io, mixer, assets);
    sat.link_up(1000);
    sat.tick(1000 + Satellite::kDiagS + 1);
    CHECK_EQ(io.count("diag"), 0);
  }
  DiagIO io;
  io.heap_largest = 30000;
  Mixer mixer(16000, 4);
  Satellite sat(io, mixer, assets);
  sat.link_up(1000);
  CHECK_EQ(io.last("hello")["diag"]["heap_largest"].as<int>(), 30000);
  sat.tick(1000 + Satellite::kDiagS - 1);
  CHECK_EQ(io.count("diag"), 0);  // the hello carried it
  sat.tick(1000 + Satellite::kDiagS);
  CHECK_EQ(io.count("diag"), 1);
  auto d = io.last("diag");
  CHECK_EQ(std::string(d["why"] | ""), std::string("periodic"));
  CHECK_EQ(d["diag"]["heap_free"].as<int>(), 61000);
  CHECK_EQ(d["diag"]["heap_min"].as<int>(), 48000);
  CHECK_EQ(d["diag"]["heap_largest"].as<int>(), 30000);
  CHECK_EQ(d["diag"]["links"].as<int>(), 1);
  // a sleep sound starts: a diag kDiagAfterS later, once the board's audio is running
  const double t = 1000 + Satellite::kDiagS + 10;
  sat.handle_text(R"({"t":"sound.play","sound":"brown","volume":4})", t);
  size_t gn = 0;
  auto pcm = render_recipe(*recipe_for("brown"), 5.0f, 16000, gn);
  sat.sound_generated("brown", pcm, gn, t);
  CHECK(mixer.playing());
  sat.tick(t + Satellite::kDiagAfterS - 1);
  CHECK_EQ(io.count("diag"), 1);
  sat.tick(t + Satellite::kDiagAfterS);
  CHECK_EQ(io.count("diag"), 2);
  CHECK_EQ(std::string(io.last("diag")["why"] | ""), std::string("sound_started"));
  // then periodic again, a whole period after that one
  sat.tick(t + Satellite::kDiagAfterS + Satellite::kDiagS - 1);
  CHECK_EQ(io.count("diag"), 2);
  sat.tick(t + Satellite::kDiagAfterS + Satellite::kDiagS);
  CHECK_EQ(io.count("diag"), 3);
  CHECK_EQ(std::string(io.last("diag")["why"] | ""), std::string("periodic"));
  // a download that ends
  const double f = t + 2 * Satellite::kDiagS - 100;
  sat.sound_fetched("rain", nullptr, 0, f);
  sat.tick(f + Satellite::kDiagAfterS);
  CHECK_EQ(io.count("diag"), 4);
  CHECK_EQ(std::string(io.last("diag")["why"] | ""), std::string("sound_fetched"));
  // offline: nothing is sent, and the next link starts the period again from its hello
  sat.link_down(f + 10);
  sat.tick(f + 10 + 2 * Satellite::kDiagS);
  CHECK_EQ(io.count("diag"), 4);
  const double u = f + 20 + 2 * Satellite::kDiagS;
  sat.link_up(u);
  sat.tick(u + Satellite::kDiagS - 1);
  CHECK_EQ(io.count("diag"), 4);
  sat.tick(u + Satellite::kDiagS);
  CHECK_EQ(io.count("diag"), 5);
  CHECK_EQ(io.last("diag")["diag"]["links"].as<int>(), 2);
}

// The link is tried again forever (#166): backoff on failed connects, a lookup after a few, and a lookup that finds
// nothing goes back to the known address. The server's advert may be off, and the device then searched forever.
static void test_reconnect_forever() {
  using R = Reconnect;
  int failures = 0;
  // a link that drops (it had come up) doesn't count: try again in 2 s
  auto r = R::link_lost(failures, false, true);
  CHECK_EQ(failures, 0);
  CHECK(!r.find && r.delay_s == 2.0);
  // failed connects back off 2, 5, 10, 30, then look the server up
  const double want[] = {2, 5, 10, 30};
  for (double w : want) {
    r = R::link_lost(failures, true, true);
    CHECK(!r.find);
    CHECK_EQ(r.delay_s, w);
  }
  r = R::link_lost(failures, true, true);
  CHECK(r.find);
  CHECK_EQ(failures, 0);
  // the lookup finds nothing: back to the known address, and the backoff starts again
  r = R::find_failed(true);
  CHECK(!r.find);
  CHECK_EQ(r.delay_s, 2.0);
  // round and round, for a day of a server that is gone: every step is a connect or a lookup, never a stop, and
  // never more than a minute apart
  int connects = 0, finds = 0;
  double t = 0;
  bool finding = false;
  while (t < 86400) {
    r = finding ? R::find_failed(true) : R::link_lost(failures, true, true);
    CHECK(r.delay_s > 0 && r.delay_s <= 60);
    t += r.delay_s;
    finding = r.find;
    (r.find ? finds : connects)++;
  }
  CHECK(connects > 1000);
  CHECK(finds > 100);
  // a typed server is never looked up: the backoff stays at a minute
  failures = 0;
  for (int i = 0; i < 20; i++)
    r = R::link_lost(failures, true, false);
  CHECK(!r.find);
  CHECK_EQ(r.delay_s, 60.0);
  // no address known yet (first boot): only looking again makes sense
  r = R::find_failed(false);
  CHECK(r.find);
  CHECK_EQ(r.delay_s, R::kFindAgainS);
  // the watchdogs give the client's own 10 s network timeout room
  CHECK(R::kConnectTimeoutS > 10.0);
}

static void test_fixtures() {
  check_fixture("pair_hello.json", pair_hello("satellite1-a1b2c3", "satellite1-dev", "satellite1"));
  Assets assets;
  Mixer mixer(16000, 4);  // the board's 4 s of reply speech (playout_s)
  DiagIO io;
  Satellite sat(io, mixer, assets);
  sat.set_fw("satellite1-dev");
  sat.set_board("satellite1");
  sat.set_wake_words({"hey_jarvis", "okay_nabu"});
  MediaCaps media;  // as homespeak.yaml configures the Satellite1's player (1.9)
  media.formats = {"flac", "mp3", "wav"};
  media.rates = {44100, 48000};
  media.channels = 2;
  media.buffer_s = 7.0f;
  sat.set_media(media);
  sat.link_up(1000);
  check_fixture("device_hello.json", io.sent.empty() ? std::string() : io.sent.front());
}

// Why a link ended (1.13): the board's reason, the memory and what was going on then, in the next hello's
// diag.drop, once; and what was going on when internal RAM was lowest (diag.heap_min_during).
static void test_link_drop_diag() {
  Assets assets;
  Mixer mixer(16000, 4);
  DiagIO io;
  io.heap_largest = 30000;
  Satellite sat(io, mixer, assets);
  MediaCaps caps;
  caps.formats = {"flac"};
  caps.rates = {48000};
  sat.set_media(caps);
  sat.note_heap_min(60000, 990);  // before the first link
  sat.link_up(1000);
  auto h = io.last("hello");
  CHECK(h["diag"]["drop"].isNull());  // nothing dropped yet
  CHECK_EQ(std::string(h["diag"]["heap_min_during"] | ""), std::string("offline"));
  CHECK_EQ(h["diag"]["heap_min_at_s"].as<int>(), 990);
  sat.handle_text(R"({"t":"media.play","url":"http://h/media/a","format":"flac"})", 1001);
  sat.media_state(MediaState::PLAYING, 1002);
  sat.note_heap_min(61000, 1003);  // not lower: kept as it was
  sat.note_heap_min(20000, 1004);
  sat.tick(1002 + Satellite::kDiagAfterS);
  CHECK_EQ(std::string(io.last("diag")["why"] | ""), std::string("music_started"));
  CHECK_EQ(std::string(io.last("diag")["diag"]["heap_min_during"] | ""), std::string("music"));
  CHECK_EQ(io.last("diag")["diag"]["heap_min_at_s"].as<int>(), 1004);
  CHECK(io.last("diag")["diag"]["drop"].isNull());
  sat.link_down(1010, "transport errno 11 (send)");
  sat.link_down(1011, "ignored: already down");
  sat.link_up(1020);
  JsonDocument hv = io.last("hello");
  JsonVariantConst d = hv["diag"]["drop"];
  CHECK_EQ(std::string(d["why"] | ""), std::string("transport errno 11 (send)"));
  CHECK_EQ(std::string(d["during"] | ""), std::string("music"));
  CHECK_EQ(d["at_s"].as<int>(), 1010);
  CHECK_EQ(d["heap_free"].as<int>(), 61000);
  CHECK_EQ(d["heap_min"].as<int>(), 48000);
  CHECK_EQ(d["heap_largest"].as<int>(), 30000);
  sat.tick(1020 + Satellite::kDiagS);
  CHECK(io.last("diag")["diag"]["drop"].isNull());  // said once
  sat.link_down(1700);  // no reason given
  sat.link_up(1710);
  CHECK_EQ(std::string(io.last("hello")["diag"]["drop"]["why"] | ""), std::string("unknown"));
  CHECK_EQ(std::string(io.last("hello")["diag"]["drop"]["during"] | ""), std::string("idle"));
  // music stopped by the server (media.stop): a diag after it too
  sat.handle_text(R"({"t":"media.play","url":"http://h/media/b","format":"flac"})", 1720);
  sat.media_state(MediaState::PLAYING, 1721);
  sat.tick(1721 + Satellite::kDiagAfterS);
  CHECK_EQ(std::string(io.last("diag")["why"] | ""), std::string("music_started"));
  sat.handle_text(R"({"t":"media.stop"})", 1730);
  sat.media_state(MediaState::STOPPED, 1731);
  sat.tick(1730 + Satellite::kDiagAfterS);
  CHECK_EQ(std::string(io.last("diag")["why"] | ""), std::string("music_stopped"));
}

static void test_fw_offer() {
  auto check = [](const char *json, const char *board = "satellite1", const char *variant = "std",
                  size_t max = 1 << 20) { return fw_check_offer(json, board, variant, max, kTestKey); };
  FwCheck c = check(kGood);
  CHECK(c.ok);
  CHECK_EQ(c.offer.id, std::string("offer-0123456789abcdef"));
  CHECK_EQ(c.offer.version, std::string("satellite1-abc1234"));
  CHECK_EQ(c.offer.path, std::string("/v1/firmware/offer-0123456789abcdef.bin"));
  CHECK_EQ(c.offer.size, kImageSize);
  CHECK_EQ(c.offer.build, 7u);
  uint8_t sha[32];
  CHECK(fw_hex32(kImageSha, sha));
  CHECK(std::memcmp(sha, c.offer.sha256, 32) == 0);
  for (const char *bad : {kWrongKey, kTampered, kWrongSize, kWrongVersion, kBadPath, kNoBuild})
    CHECK(!check(bad).ok);
  CHECK(!fw_check_offer(kGood, "satellite1", "std", 1 << 20).ok);  // the release key didn't sign it
  CHECK(!check(kGood, "sunton-4.3").ok);
  CHECK(!check(kGood, "satellite1", "p2only").ok);
  CHECK(!check(kGood, "satellite1", "std", 100).ok);
  CHECK(!check("{\"t\":\"fw.cancel\",\"id\":\"x\"}").ok);
  CHECK(!check("not json").ok);
  // RFC 8032 section 7.1, test 1 (the empty message).
  uint8_t pub[32], sig[64];
  CHECK(fw_hex32("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", pub));
  CHECK(fw_hex32("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155", sig));
  CHECK(fw_hex32("5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b", sig + 32));
  CHECK_EQ(crypto_ed25519_check(sig, pub, nullptr, 0), 0);
  sig[0] ^= 1;
  CHECK(crypto_ed25519_check(sig, pub, nullptr, 0) != 0);
  std::string out;
  CHECK(fw_base64_decode("aGVsbG8=", &out) && out == "hello");
  CHECK(!fw_base64_decode("aGV*bG8=", &out));
  CHECK_EQ(fw_cancel_id("{\"t\":\"fw.cancel\",\"id\":\"x1\"}"), std::string("x1"));
  CHECK_EQ(fw_cancel_id("{\"t\":\"fw.offer\",\"id\":\"x1\"}"), std::string(""));
  CHECK_EQ(fw_progress_json("a", 40), std::string("{\"t\":\"fw.progress\",\"id\":\"a\",\"pct\":40}"));
  CHECK_EQ(fw_result_json("a", false, "no"), std::string("{\"t\":\"fw.result\",\"id\":\"a\",\"ok\":false,\"error\":\"no\"}"));
  CHECK_EQ(fw_state_json("v2", "valid", ""), std::string("{\"t\":\"fw.state\",\"fw\":\"v2\",\"ota\":\"valid\"}"));
}

// sound.fetch (protocol 1.8, #26): the full sha256 is what the board checks, and only from the link's own origin.
static void test_sound_fetch_rules() {
  CHECK(sound_url_ok("https://h:8766/sounds/rain.nsnd", "h", 8766));
  CHECK(sound_url_ok("https://[fd00::1]:8766/sounds/rain.nsnd", "fd00::1", 8766));
  CHECK(!sound_url_ok("https://h:8767/sounds/rain.nsnd", "h", 8766));        // another port
  CHECK(!sound_url_ok("http://h:8766/sounds/rain.nsnd", "h", 8766));         // not TLS
  CHECK(!sound_url_ok("https://h:8766@evil/sounds/rain.nsnd", "h", 8766));   // userinfo trick
  CHECK(!sound_url_ok("https://h.evil:8766/sounds/rain.nsnd", "h", 8766));
  CHECK(!sound_url_ok("https://h:8766/", "h", 8766));                        // no path
  CHECK(!sound_url_ok("https://h:8766/x", "", 8766));
  const std::string full = sha256_hex(reinterpret_cast<const uint8_t *>("abc"), 3);
  CHECK(sound_hash_ok(full, full));
  std::string upper = full;
  for (auto &c : upper)
    c = static_cast<char>(std::toupper(static_cast<unsigned char>(c)));
  CHECK(sound_hash_ok(upper, full));
  CHECK(sound_hash_ok(full.substr(0, 16), full));    // an older server's 16-hex prefix
  CHECK(!sound_hash_ok(full.substr(0, 15), full));   // shorter than that proves nothing
  CHECK(!sound_hash_ok("", full));                   // none: refused
  std::string wrong = full;
  wrong[63] = wrong[63] == '0' ? '1' : '0';
  CHECK(!sound_hash_ok(wrong, full));               // right prefix, wrong file
  CHECK(!sound_hash_ok(full + "0", full));
  CHECK(!sound_hash_ok(std::string(16, 'z'), std::string(64, 'z')));  // not hex

  Assets assets;
  Mixer mixer(16000, 2);
  FakeIO io;
  Satellite sat(io, mixer, assets);
  sat.link_up(1000);
  sat.handle_text(R"({"t":"sound.fetch","id":"rain","url":"https://h:8766/sounds/rain.nsnd","size":1,)"
                  R"("hash":")" + full.substr(0, 16) + R"(","sha256":")" + full + R"("})", 1001);
  sat.handle_text(R"({"t":"sound.fetch","id":"sea","url":"https://h:8766/sounds/sea.nsnd","size":1,)"
                  R"("hash":")" + full.substr(0, 16) + R"("})", 1001);
  CHECK_EQ(io.fetches.size(), 2u);
  CHECK_EQ(io.fetches[0], "rain https://h:8766/sounds/rain.nsnd " + full);  // 1.8: the whole hash wins
  CHECK_EQ(io.fetches[1], "sea https://h:8766/sounds/sea.nsnd " + full.substr(0, 16));  // an older server
}

// The timers list and the server clock kept across a restart (#28): a 7 AM alarm still rings after a 3 AM power
// blip with the server down, once the board has a wall clock again; never against a guessed one.
static void test_kept_timers() {
  Assets assets;
  std::string blob;
  {
    Mixer mixer(16000, 2);
    FakeIO io;
    Satellite sat(io, mixer, assets);
    sat.link_up(100);
    // the server's clock is 30 s ahead of the wall clock, which is 4900 s ahead of the uptime
    io.wall = 100 + 4900;
    sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":8},"server_time":5030,"config":{},"timers":[]})",
                    100);
    CHECK(sat.clock_known());
    CHECK_EQ(io.saves.size(), 1u);
    CHECK_EQ(parse(io.saves.back())["wall_offset"].as<double>(), 30.0);
    sat.handle_text(R"({"t":"timers","list":[)"
                    R"({"id":"a1","kind":"alarm","name":"7 AM alarm","duration_s":0,"ends_at":5300},)"
                    R"({"id":"t1","kind":"timer","name":"tea","duration_s":60,"ends_at":5090},)"
                    R"({"id":"t2","kind":"timer","name":"eggs","duration_s":60,"ends_at":5100}]})",
                    101);
    CHECK_EQ(io.saves.size(), 2u);
    auto kept = parse(io.saves.back());
    CHECK_EQ(kept["v"].as<int>(), 1);
    CHECK_EQ(kept["timers"].size(), 3u);
    CHECK_EQ(std::string(kept["timers"][0]["name"] | ""), std::string("7 AM alarm"));
    // the same list again, and clock jitter under 2 s, write nothing (flash wear)
    sat.handle_text(R"({"t":"timers","list":[)"
                    R"({"id":"a1","kind":"alarm","name":"7 AM alarm","duration_s":0,"ends_at":5300},)"
                    R"({"id":"t1","kind":"timer","name":"tea","duration_s":60,"ends_at":5090},)"
                    R"({"id":"t2","kind":"timer","name":"eggs","duration_s":60,"ends_at":5100}]})",
                    102);
    io.wall = 103 + 4900 + 1.2;
    sat.tick(103);
    CHECK_EQ(io.saves.size(), 2u);
    // t1 rings and is stopped here, with the server down: that is kept too
    sat.link_down(150);
    io.wall = 161 + 4900;
    sat.tick(161);
    CHECK(sat.ringing(161));
    sat.action_press(162);
    CHECK(!sat.ringing(162));
    blob = io.saves.back();
    CHECK_EQ(parse(blob)["silenced"].size(), 1u);
    CHECK_EQ(std::string(parse(blob)["silenced"][0] | ""), std::string("t1"));
  }
  {
    // a power-on: no wall clock, the server still down. The timers come back but don't ring against a guess,
    // not even one the server had marked ringing.
    Mixer mixer(16000, 2);
    FakeIO io;
    Satellite sat(io, mixer, assets);
    sat.restore(blob, 2);
    CHECK(!sat.clock_known());
    CHECK(io.saves.empty());  // restoring writes nothing back
    sat.tick(3);
    CHECK(!sat.ringing(3));
    CHECK(!sat.timer_active(3));
    CHECK_EQ(io.count("timer.rang"), 0);
    // SNTP (or the RTC) gives the wall clock: the server's clock is wall + 30, so t2 (5100) is due at wall 5070
    io.wall = 5060;
    sat.tick(10);
    CHECK(sat.clock_known());
    CHECK(sat.timer_active(10));
    CHECK(!sat.ringing(10));
    CHECK_EQ(sat.first_timer(10).seconds_left, 10u);
    io.wall = 5071;
    sat.tick(21);
    CHECK(sat.ringing(21));
    CHECK(sat.led_state(21) == LedState::RINGING);
    CHECK(!mixer.playing());  // a ring, never the sleep sound from before the restart
    auto rung = sat.ringing_ids(21);
    CHECK_EQ(rung.size(), 1u);
    CHECK_EQ(rung[0], std::string("t2"));  // t1 was stopped before the restart: it stays stopped
    // the server comes back: its list replaces what was kept, and that is saved
    sat.link_up(30);
    const size_t saves = io.saves.size();
    sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":8},"server_time":5101,"config":{},"timers":[]})",
                    30);
    CHECK(!sat.ringing(30));
    CHECK_EQ(io.saves.size(), saves + 1);
    CHECK_EQ(parse(io.saves.back())["timers"].size(), 0u);
  }
  {
    // a restart the RTC lived through: the wall clock is there at once, and the alarm rings on time
    Mixer mixer(16000, 2);
    FakeIO io;
    io.wall = 5200;
    Satellite sat(io, mixer, assets);
    sat.restore(blob, 1);
    CHECK(sat.clock_known());
    sat.tick(2);  // t2 ended 130 s ago, inside its 5-minute ring: it rings late rather than not at all
    CHECK(sat.ringing(2));
    CHECK_EQ(sat.ringing_ids(2)[0], std::string("t2"));
    sat.action_press(3);
    io.wall = 5199 + 70;  // the wall clock runs on with the uptime
    sat.tick(70);
    CHECK(!sat.ringing(70));  // a1 ends at server 5300 = wall 5270 = uptime 71
    io.wall = 5199 + 71;
    sat.tick(71);
    CHECK(sat.ringing(71));
    CHECK_EQ(sat.ringing_ids(71)[0], std::string("a1"));
  }
  {
    // a clock recovered from the RTC follows SNTP's correction (until a welcome); the kept offset doesn't move
    Mixer mixer(16000, 2);
    FakeIO io;
    io.wall = 5000;  // the server's clock is wall + 30: 5030 at uptime 1; the first timer (t1) ends at 5090
    Satellite sat(io, mixer, assets);
    sat.restore(blob, 1);
    CHECK_EQ(sat.first_timer(1).seconds_left, 60u);
    io.wall = 5041;  // SNTP: the RTC was 40 s slow
    sat.tick(2);
    CHECK_EQ(sat.first_timer(2).seconds_left, 19u);
    CHECK(io.saves.empty());
  }
  {
    // a snooze pressed with the server down survives a restart: after the welcome the server hears timer.snooze
    // (the alarm comes back in 9 minutes), never timer.stop (it would be gone)
    std::string snoozed;
    {
      Mixer mixer(16000, 2);
      FakeIO io;
      Satellite sat(io, mixer, assets);
      sat.link_up(1);
      sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":8},"server_time":5000,"config":{},"timers":[)"
                      R"({"id":"a1","kind":"alarm","name":"7 AM alarm","duration_s":0,"ends_at":5010}]})", 1);
      sat.link_down(5);
      io.linked = false;
      sat.tick(11);
      CHECK(sat.ringing(11));
      sat.snooze(12);
      CHECK(!sat.ringing(12));
      snoozed = io.saves.back();
      CHECK(parse(snoozed)["snooze"].as<bool>());
    }
    Mixer mixer(16000, 2);
    FakeIO io;
    Satellite sat(io, mixer, assets);
    sat.restore(snoozed, 1);
    sat.link_up(2);
    sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":8},"server_time":5020,"config":{},"timers":[)"
                    R"({"id":"a1","kind":"alarm","name":"7 AM alarm","duration_s":0,"ends_at":5010,"ringing":true}]})",
                    2);
    CHECK_EQ(io.count("timer.snooze"), 1);
    CHECK_EQ(io.count("timer.stop"), 0);
    CHECK(parse(io.saves.back())["snooze"].isNull());  // told: no longer kept
  }
  {
    // unreadable or empty: nothing kept, nothing rung
    Mixer mixer(16000, 2);
    FakeIO io;
    io.wall = 5000;
    Satellite sat(io, mixer, assets);
    sat.restore("", 1);
    sat.restore("{not json", 1);
    sat.restore(R"({"v":2,"timers":[]})", 1);
    CHECK(!sat.clock_known());
    CHECK(io.saves.empty());
  }
  {
    // at most kMaxKeptTimers are kept, and long names are cut
    Mixer mixer(16000, 2);
    FakeIO io;
    Satellite sat(io, mixer, assets);
    sat.link_up(1);
    sat.handle_text(R"({"t":"welcome","proto":{"major":1,"minor":8},"server_time":5000,"config":{},"timers":[]})", 1);
    std::string list = R"({"t":"timers","list":[)";
    for (int i = 0; i < 20; i++)
      list += std::string(i ? "," : "") + R"({"id":"t)" + std::to_string(i) + R"(","kind":"timer","name":")" +
              std::string(100, 'x') + R"(","duration_s":60,"ends_at":9000})";
    sat.handle_text(list + "]}", 2);
    auto kept = parse(io.saves.back());
    CHECK_EQ(kept["timers"].size(), Satellite::kMaxKeptTimers);
    CHECK_EQ(std::string(kept["timers"][0]["name"] | "").size(), 64u);
    CHECK(kept["wall_offset"].isNull());  // no wall clock on this board yet
  }
}

// ------------------------------------------------------------------------------------------------------ music
static void test_media_url_rules() {
  // protocol 1.9: only /media/<id> on the host the link came in on, http or https, any port
  CHECK(media_url_ok("http://homespeak.lan:8765/media/AbC_12-x", "homespeak.lan"));
  CHECK(media_url_ok("https://homespeak.lan:8766/media/abc", "homespeak.lan"));
  CHECK(media_url_ok("http://HomeSpeak.LAN/media/abc", "homespeak.lan"));
  CHECK(media_url_ok("http://[fd00::5]:8765/media/abc", "fd00::5"));
  CHECK(media_url_ok("http://192.168.1.5:8765/media/abc", "192.168.1.5"));
  CHECK(!media_url_ok("http://other.lan:8765/media/abc", "homespeak.lan"));       // another host
  CHECK(!media_url_ok("http://homespeak.lan.evil:8765/media/abc", "homespeak.lan"));
  CHECK(!media_url_ok("http://homespeak.lan@evil:8765/media/abc", "homespeak.lan"));  // userinfo
  CHECK(!media_url_ok("http://homespeak.lan:8765/sounds/rain.nsnd", "homespeak.lan"));  // not /media/
  CHECK(!media_url_ok("http://homespeak.lan:8765/media/", "homespeak.lan"));
  CHECK(!media_url_ok("http://homespeak.lan:8765/media/a?x=1", "homespeak.lan"));
  CHECK(!media_url_ok("http://homespeak.lan:8765/media/../x", "homespeak.lan"));
  CHECK(!media_url_ok("http://homespeak.lan:87x5/media/a", "homespeak.lan"));
  CHECK(!media_url_ok("file:///media/a", "homespeak.lan"));
  CHECK(!media_url_ok("ftp://homespeak.lan/media/a", "homespeak.lan"));
  CHECK(!media_url_ok("http://homespeak.lan:8765/media/a", ""));
  CHECK(!media_url_ok("http://[fd00::5]x/media/a", "fd00::5"));
}

static void test_media() {
  Assets assets;
  Mixer mixer(16000, 4);
  {
    FakeIO io;  // no media caps: no caps.media, and media.play is ignored
    Satellite sat(io, mixer, assets);
    sat.link_up(1000);
    CHECK(io.last("hello")["caps"]["media"].isNull());
    sat.handle_text(R"({"t":"media.play","url":"http://h/media/a","format":"flac"})", 1001);
    CHECK(io.media.empty() && io.count("media.state") == 0);
  }
  FakeIO io;
  Satellite sat(io, mixer, assets);
  CHECK_EQ(sat.media_duck_db(999), 0);  // no Homespeak music: other music on the player isn't turned down
  MediaCaps caps;
  caps.formats = {"flac", "mp3", "wav"};
  caps.rates = {44100, 48000};
  caps.channels = 2;
  caps.buffer_s = 7.0f;
  sat.set_media(caps);
  sat.link_up(1000);
  JsonDocument hello = io.last("hello");
  JsonVariantConst m = hello["caps"]["media"];
  CHECK_EQ(std::string(m["formats"][0] | ""), std::string("flac"));
  CHECK_EQ(m["formats"].size(), size_t(3));
  CHECK_EQ(m["rates"][1].as<int>(), 48000);
  CHECK_EQ(m["channels"].as<int>(), 2);
  CHECK_EQ(m["buffer_s"].as<double>(), 7.0);
  CHECK(m["max_kbps"].isNull());
  // play: the board is told the URL and the volume; the server hears buffering, then what the player says
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/a","format":"flac","rate":48000,"channels":2})",
                  1001);
  CHECK_EQ(io.media.back(), std::string("play http://h:8765/media/a"));
  CHECK_EQ(sat.media_duck_db(1001), 18);  // volume 4: 6 steps of 3 dB down on the music's own input
  CHECK_EQ(std::string(io.last("media.state")["state"] | ""), std::string("buffering"));
  sat.media_state(MediaState::STOPPED, 1001.5);  // the player's idle while the stream opens: still buffering
  CHECK_EQ(io.count("media.state"), 1);
  CHECK(sat.strict_stop_word());  // buffering: on a skip the old track can still be heard
  const uint32_t before_play = sat.revision();
  sat.media_state(MediaState::PLAYING, 1002);
  CHECK_EQ(std::string(io.last("media.state")["state"] | ""), std::string("playing"));
  // over the music the stop word needs 0.85, ducked under a reply or not; the YAML hears of the change
  CHECK(sat.strict_stop_word());
  CHECK(sat.revision() != before_play);
  CHECK_EQ(int(Satellite::stop_word_cutoff(sat.strict_stop_word(), 127)), int(Satellite::kStrictStopCutoff));
  CHECK_EQ(int(Satellite::stop_word_cutoff(true, 240)), 240);  // never lower than the model's own
  CHECK_EQ(int(Satellite::stop_word_cutoff(false, 127)), 127);
  sat.media_state(MediaState::PLAYING, 1002.5);  // no change: nothing sent
  CHECK_EQ(io.count("media.state"), 2);
  const uint32_t rev = sat.revision();
  sat.handle_text(R"({"t":"media.volume","level":7})", 1003);
  CHECK_EQ(sat.media_duck_db(1003), 9);
  CHECK(sat.revision() != rev);  // the YAML hears of it and sets the input's level
  CHECK_EQ(io.last("media.state")["volume"].as<int>(), 7);
  sat.handle_text(R"({"t":"media.volume","level":40})", 1003);
  CHECK_EQ(sat.media_duck_db(1003), 0);
  sat.handle_text(R"({"t":"media.volume","level":0})", 1003);
  CHECK_EQ(sat.media_duck_db(1003), Satellite::kMediaSilentDb);
  sat.handle_text(R"({"t":"media.volume","level":10})", 1003);
  // a turn ducks the music by 20 dB more, on top of its volume (it isn't paused)
  sat.handle_text(R"({"t":"turn_start","turn":1})", 1003);
  CHECK_EQ(sat.media_duck_db(1003), Satellite::kMediaDuckDb);
  sat.handle_text(R"({"t":"speaking"})", 1003);
  CHECK(sat.wants_stop_word(1003) && sat.strict_stop_word());  // the reply over the music: on, and strict
  CHECK(io.media.back() != std::string("pause"));
  sat.handle_text(R"({"t":"turn_end","turn":1,"reason":"done"})", 1003.5);
  CHECK_EQ(sat.media_duck_db(1004), 0);
  sat.handle_text(R"({"t":"media.pause"})", 1004);
  CHECK_EQ(io.media.back(), std::string("pause"));
  sat.media_state(MediaState::PAUSED, 1004);
  CHECK(!sat.strict_stop_word());  // paused: no music to mistake for it
  sat.handle_text(R"({"t":"media.pause"})", 1004);  // already paused: not told twice
  CHECK_EQ(std::count(io.media.begin(), io.media.end(), std::string("pause")), 1);
  sat.handle_text(R"({"t":"media.resume"})", 1005);
  CHECK_EQ(io.media.back(), std::string("resume"));
  sat.media_state(MediaState::PLAYING, 1005);
  // the track ends: stopped, and the player's input is back at 0 dB for anyone else's music
  sat.handle_text(R"({"t":"media.volume","level":4})", 1099);
  sat.media_state(MediaState::STOPPED, 1100);
  CHECK_EQ(std::string(io.last("media.state")["state"] | ""), std::string("stopped"));
  CHECK(!sat.strict_stop_word());
  CHECK_EQ(sat.media_duck_db(1100), 0);
  // a stream that never starts is an error after kMediaStartS, and the player is stopped
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/b"})", 1200);
  sat.tick(1200 + Satellite::kMediaStartS - 1);
  CHECK_EQ(std::string(io.last("media.state")["state"] | ""), std::string("buffering"));
  CHECK(sat.strict_stop_word());
  const uint32_t before_error = sat.revision();
  sat.tick(1200 + Satellite::kMediaStartS + 1);
  CHECK(sat.revision() != before_error && !sat.strict_stop_word());  // the error: back to the model's own cutoff
  JsonDocument e = io.last("media.state");
  CHECK_EQ(std::string(e["state"] | ""), std::string("error"));
  CHECK_EQ(std::string(e["error"] | ""), std::string("the stream didn't start"));
  CHECK_EQ(io.media.back(), std::string("stop"));
  // the board's own error, cut short
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/c"})", 1300);
  sat.media_state(MediaState::ERROR, 1301, std::string(200, 'x'));
  CHECK_EQ(std::string(io.last("media.state")["error"] | "").size(), size_t(80));
  // stop
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/d"})", 1400);
  sat.media_state(MediaState::PLAYING, 1401);
  sat.handle_text(R"({"t":"media.stop"})", 1402);
  CHECK_EQ(io.media.back(), std::string("stop"));
  CHECK_EQ(std::string(io.last("media.state")["state"] | ""), std::string("stopped"));
  // the link going stops the music; the next link plays nothing until told
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/e"})", 1500);
  sat.media_state(MediaState::PLAYING, 1501);
  const size_t told = io.media.size();
  sat.link_down(1502);
  CHECK_EQ(io.media.size(), told + 1);
  CHECK_EQ(io.media.back(), std::string("stop"));
  CHECK(sat.media() == MediaState::STOPPED);
  const int states = io.count("media.state");
  sat.link_up(1510);
  sat.media_state(MediaState::STOPPED, 1511);   // the player's idle after the relink: said once, as stopped
  CHECK_EQ(io.count("media.state"), states + 1);
  sat.handle_text(R"({"t":"media.play"})", 1512);  // no URL: ignored
  CHECK_EQ(io.media.size(), told + 1);
  // a skip: a new stream while one plays. The board's player says PLAYING (read afresh after the play), then IDLE
  // as the old stream closes: playing, not stopped, and no "didn't start" error 15 s later (seen Dec 24 2026)
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/f"})", 1600);
  sat.media_state(MediaState::PLAYING, 1601);
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/g"})", 1610);
  CHECK_EQ(io.media.back(), std::string("play http://h:8765/media/g"));
  sat.media_state(MediaState::PLAYING, 1610.1);
  CHECK(sat.media() == MediaState::PLAYING);
  sat.media_state(MediaState::STOPPED, 1610.6);
  CHECK(sat.media() == MediaState::PLAYING);
  sat.tick(1610 + Satellite::kMediaStartS + 1);
  CHECK(sat.media() == MediaState::PLAYING);
  CHECK(std::string(io.last("media.state")["state"] | "") == std::string("playing"));
  sat.media_state(MediaState::STOPPED, 1700);  // the stream really ended: stopped
  CHECK(sat.media() == MediaState::STOPPED);
  // a skip the player drops: the URL comes as the old track ends, ESPHome's player counts that as the track
  // finishing and moves past the new URL, and stays idle (the Satellite1, Dec 24 2026). Idle kMediaRetryS after
  // the play, the URL is given once more, and the start timeout begins again.
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/h"})", 1800);
  sat.media_state(MediaState::PLAYING, 1801);
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/i"})", 1810);
  sat.media_state(MediaState::PLAYING, 1810.05);  // the old stream, read afresh
  sat.media_state(MediaState::STOPPED, 1810.2);   // the old one ends, and nothing starts
  sat.tick(1810.2 + Satellite::kMediaRetryS - 0.1);
  CHECK_EQ(std::count(io.media.begin(), io.media.end(), std::string("play http://h:8765/media/i")), 1);
  const uint32_t before_retry = sat.revision();
  sat.tick(1810.2 + Satellite::kMediaRetryS + 0.1);
  CHECK(sat.revision() != before_retry);  // the YAML hears of the retry's buffering (the stop word's cutoff)
  CHECK_EQ(std::count(io.media.begin(), io.media.end(), std::string("play http://h:8765/media/i")), 2);
  CHECK(sat.media() == MediaState::BUFFERING);
  CHECK_EQ(std::string(io.last("media.state")["state"] | ""), std::string("buffering"));
  sat.media_state(MediaState::STOPPED, 1811.5);   // the retry's own idle as it opens: still buffering
  sat.tick(1813);
  sat.tick(1815);
  CHECK_EQ(std::count(io.media.begin(), io.media.end(), std::string("play http://h:8765/media/i")), 2);  // once only
  sat.tick(1811.3 + Satellite::kMediaStartS - 1);
  CHECK(sat.media() == MediaState::BUFFERING);   // the start timeout counts from the retry
  sat.media_state(MediaState::PLAYING, 1820);
  CHECK(sat.media() == MediaState::PLAYING);
  // a skip the player takes: idle briefly between the streams, then playing; no retry
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/j"})", 1900);
  sat.media_state(MediaState::STOPPED, 1900.1);
  sat.tick(1900.5);
  sat.media_state(MediaState::PLAYING, 1900.6);
  sat.tick(1902);
  CHECK_EQ(std::count(io.media.begin(), io.media.end(), std::string("play http://h:8765/media/j")), 1);
  // a track that ends well after its play isn't played again
  sat.media_state(MediaState::STOPPED, 1910);
  sat.tick(1912);
  CHECK_EQ(std::count(io.media.begin(), io.media.end(), std::string("play http://h:8765/media/j")), 1);
  CHECK(sat.media() == MediaState::STOPPED);
  // a play stopped at once isn't asked again either
  sat.handle_text(R"({"t":"media.play","url":"http://h:8765/media/k"})", 2000);
  sat.handle_text(R"({"t":"media.stop"})", 2000.1);
  sat.media_state(MediaState::STOPPED, 2000.2);
  sat.tick(2002);
  CHECK_EQ(std::count(io.media.begin(), io.media.end(), std::string("play http://h:8765/media/k")), 1);
}

int main() {
  test_fixtures();
  test_wire();
  test_pairing();
  test_sha256();
  test_sounds();
  test_micgain();
  test_mixer();
  test_satellite();
  test_satellite_without_psram();
  test_sound_checked_on_the_worker();
  test_link_soak();
  test_preroll_skips_own_voice();
  test_ring_alerts_and_doorbell();
  test_wake_over_a_ring();
  test_hello_diag();
  test_diag_message();
  test_link_drop_diag();
  test_reconnect_forever();
  test_fw_offer();
  test_sound_fetch_rules();
  test_kept_timers();
  test_media_url_rules();
  test_media();
  std::printf("%d checks, %d failed\n", g_checks, g_failed);
  return g_failed == 0 ? 0 : 1;
}
