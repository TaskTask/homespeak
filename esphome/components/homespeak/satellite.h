// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// The device side of Homespeak's voice protocol (docs/protocol.md) for an ESPHome board: hello and welcome, wake
// words, turns and their phases, mic and speaker frames, timers rung on the device (offline too), the wake chime,
// sleep sounds and the mute switch. The board's glue (homespeak.cpp) owns the link and the audio I/O and calls in
// from the main loop; this file has no ESP-IDF in it, so the host tests drive it with a fake link and clock.
#include <cstdint>
#include <cstdlib>
#include <functional>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <string>
#include <string_view>
#include <vector>

#include "mixer.h"
#include "sounds.h"
#include "wire.h"

namespace hs_core {

// What the LED ring shows (homespeak.yaml's control_leds maps it to FutureProofHomes' effects).
enum class LedState : uint8_t {
  STARTING,   // not on Wi-Fi yet, or the link hasn't been tried
  OFFLINE,    // no link to Homespeak
  PAIRING,    // waiting for approval on the Devices page
  IDLE,
  WAKING,     // a wake word was heard and sent; waiting for turn_start
  LISTENING,  // a turn is open (listening, a follow-up, an alert turn waiting for "stop")
  THINKING,
  SPEAKING,
  RINGING,    // a timer or alarm rings
  DOORBELL,   // the doorbell rang: one white sweep (kDoorbellS)
  ALERT,      // an urgent alert is up (protocol 1.7 `notice`): a red glow until "OK" or the button (#95)
  ERROR,      // turn_error, for 2 s
  MUTED,
};

enum class Phase : uint8_t { IDLE, LISTENING, THINKING, SPEAKING, ALERT, FOLLOW_UP };

struct TimerInfo {
  std::string id;
  std::string kind;  // timer or alarm
  std::string name;
  double ends_at = 0.0;  // server clock
  double duration_s = 0.0;
  bool ringing = false;
  bool is_alarm() const { return this->kind == "alarm"; }
};

// For the "Timer Tick" LED effect: the timer that ends first.
struct LedTimer {
  uint32_t seconds_left = 0;
  uint32_t total_seconds = 0;
};

struct DeviceConfig {
  double follow_up_s = 5.0;
  float duck_db = 18.0f;
  float min_wake_score = 0.5f;
  std::string wake_sound = "off";  // soft, bell, low or off
  int wake_volume = 0;             // 0..8
};

// The board's health, sent in hello (protocol 1.3, optional `diag`) so the server's log and the Devices page show
// why a device dropped off or played a reply badly: the Wi-Fi signal and access point, why it last restarted, how
// long it has been up, and the memory left.
struct DeviceDiag {
  std::optional<int> rssi;  // dBm
  std::string bssid;        // the access point, aa:bb:cc:dd:ee:ff
  int channel = 0;
  std::string reset;        // why it last restarted: power_on, software, panic, watchdog, brownout, ...
  uint32_t uptime_s = 0;
  uint32_t heap_free = 0;   // internal RAM, bytes
  uint32_t heap_min = 0;    // the least internal RAM free since boot
  uint32_t psram_free = 0;
  uint32_t wifi_drops = 0;  // Wi-Fi lost since boot
  uint32_t heap_largest = 0;  // the largest free block of internal RAM (1.10): what one allocation can still get
};

// Music on the device (protocol 1.9, D120): what the board's media player can take, sent in hello as caps.media.
// No formats: the device plays no music (no caps.media).
struct MediaCaps {
  std::vector<std::string> formats;  // flac, mp3, aac, wav: in the device's order of preference
  std::vector<int> rates;            // Hz
  int channels = 2;
  float buffer_s = 0.0f;  // seconds of music the player holds
  int max_kbps = 0;       // 0: no limit
  bool enabled() const { return !this->formats.empty(); }
};

// The board's music player, as media.state says it.
enum class MediaState : uint8_t { STOPPED, PLAYING, PAUSED, BUFFERING, ERROR };
const char *media_state_name(MediaState s);

// What the satellite needs from the board.
class SatelliteIO {
 public:
  virtual ~SatelliteIO() = default;
  virtual bool send_text(const std::string &json) = 0;
  virtual bool send_binary(const uint8_t *data, size_t len) = 0;
  // Bytes the link can take now without dropping audio (its send queue's room); SIZE_MAX: no limit.
  virtual size_t send_room() { return SIZE_MAX; }
  // Download a .nsnd from the server (same origin only, sound_url_ok) and keep it only if its sha256 matches `hash`
  // (sound_hash_ok: all 64 hex from a 1.8 server, 16 from an older one); answer with Satellite::sound_fetched.
  virtual void fetch_sound(const std::string &id, const std::string &url, const std::string &hash) = 0;
  // Render a generated sleep sound (slow: off the main loop); answer with Satellite::sound_generated.
  virtual void generate_sound(const std::string &id) = 0;
  // Start or stop the mic source (it runs only while a turn is open).
  virtual void set_mic(bool on) = 0;
  virtual void log(int level, const std::string &msg) = 0;  // 0 debug, 1 info, 2 warning
  // A large buffer (the pre-roll ring, 48 KB): PSRAM on the board, where internal RAM can't spare it. nullptr
  // when there is none; the caller then does without (no pre-roll), never aborts.
  virtual void *alloc_big(size_t bytes) { return std::malloc(bytes); }
  virtual void free_big(void *p) { std::free(p); }
  // The board's music player (protocol 1.9). media_play gets only a URL on the link's host (media_url_ok is the
  // board's to check, with the host it connected to; a refusal answers with media_state ERROR). The music's volume
  // is not the player's (on the Satellite1 that is the DAC's, shared with replies and sleep sounds): it is
  // media_duck_db, an attenuation of the music's own mixer input.
  virtual void media_play(const std::string &url) { (void) url; }
  virtual void media_pause() {}
  virtual void media_resume() {}
  virtual void media_stop() {}
  // The board's health for hello and the `diag` message (1.10); false: none (no `diag` is sent).
  virtual bool diag(DeviceDiag &out) {
    (void) out;
    return false;
  }
  // Kept across restarts (#28): the last timers list, what was stopped here, and the server clock against the wall
  // clock, as one small JSON blob (Satellite::state_blob). The board writes it to flash as is and hands it back to
  // Satellite::restore at boot. Called only when it changed.
  virtual void save_state(const std::string &blob) { (void) blob; }
  // The wall clock (Unix seconds) if the board has one it trusts: SNTP, or the RTC, which keeps time through a
  // software, panic or watchdog restart. Nullopt when it has none (a power-on before anything set it).
  virtual std::optional<double> wall_time() { return std::nullopt; }
};

class Satellite {
 public:
  // The wake score this device reports. microWakeWord only fires above its own cutoff (hey_jarvis 0.97, "slightly
  // sensitive") and gives the automation no probability, so every wake it reports is a confident one: 0.9 clears
  // the server's floor (0.5) and ranks above the laptop's openWakeWord threshold when two devices hear one wake.
  static constexpr float kWakeScore = 0.9f;
  static constexpr double kWakingS = 3.0;  // the "waking" LEDs without a turn_start
  // The mic audio kept while idle (#82): the last 1.5 s, sent with a wake so the server has the wake word and
  // whatever was said straight after it. 48 KB, from SatelliteIO::alloc_big (PSRAM on the board) before the first
  // hello; without it the device has no pre-roll (no caps.preroll, the mic opens at turn_start, as before 1.4).
  static constexpr size_t kPreSamples = 24000;
  static constexpr size_t kPumpSamples = 1600;  // 100 ms of audio (5 frames) per loop: well ahead of real time
  // While the device plays its own voice (reply speech still draining after turn_end, an announcement, a cue) and
  // this long after, the idle mic is not kept for the next wake's pre-roll: the wake would send the device's own
  // words to speech to text (#142). 0.4 s covers the board's output buffers and the room's echo. A sleep sound
  // doesn't count: the XMOS cancels it, and gating on it would leave no pre-roll all night.
  static constexpr size_t kOwnVoiceTailSamples = 6400;
  static constexpr double kErrorS = 2.0;
  static constexpr double kDoorbellS = 2.5;  // the doorbell's sweep
  // PSRAM kept for downloaded sleep sounds (8 MB in all, shared with the audio pipeline and the wake word models).
  static constexpr size_t kHeldBudget = 3 * 1024 * 1024;
  // A music stream that hasn't started playing this long after media.play is an error (the player stays idle).
  static constexpr double kMediaStartS = 15.0;
  static constexpr double kMediaSwitchS = 3.0;   // after a media.play, the player's IDLE is the old stream closing
  // A player still IDLE this long after a media.play never took the URL: it's given once more, if the play was
  // under kMediaRetryWindowS ago. ESPHome's player can drop a URL that comes as the old track ends (it counts the
  // old one as finished and moves its playlist past the new one; the Satellite1's skip, Dec 24 2026).
  static constexpr double kMediaRetryS = 1.0;
  static constexpr double kMediaRetryWindowS = 5.0;
  // The health (`diag`, 1.10, #166) goes to the server this often while linked, and this long after a sleep sound
  // starts or stops or a download ends (once the board's audio pipeline has started or stopped), so its log shows
  // whether internal RAM steps down per relink, per play or per download.
  static constexpr double kDiagS = 600.0;
  static constexpr double kDiagAfterS = 5.0;

  Satellite(SatelliteIO &io, Mixer &mixer, const Assets &assets);
  ~Satellite();
  Satellite(const Satellite &) = delete;
  Satellite &operator=(const Satellite &) = delete;
  bool has_preroll() const { return this->pre_ != nullptr; }

  void set_fw(std::string fw) { this->fw_ = std::move(fw); }
  // What the firmware image is for, sent in hello (protocol 1.3) so Homespeak can tell a newer build for it.
  void set_board(std::string board, std::string variant = "std") {
    this->board_ = std::move(board);
    this->variant_ = std::move(variant);
  }
  void set_wake_words(std::vector<std::string> w) { this->wake_words_ = std::move(w); }
  void set_aec(bool aec) { this->aec_ = aec; }
  void set_media(MediaCaps caps) { this->media_caps_ = std::move(caps); }
  bool has_media() const { return this->media_caps_.enabled(); }

  // ---- kept across restarts (#28)
  // At boot, before the first link: the timers and the clock from SatelliteIO::save_state. The device then rings
  // them with the server down, once it knows the server's clock: from the wall clock (now, or when the board gets
  // one) plus the server-minus-wall offset kept with them. Until then they are held, never rung against a guess.
  // Sleep sounds are not kept (a restart doesn't start them again). The server's welcome replaces all of it.
  void restore(std::string_view blob, double now);
  std::string state_blob() const;
  // The server's clock is known: from a welcome, or restored against the wall clock.
  bool clock_known() const { return this->clock_known_; }
  static constexpr size_t kMaxKeptTimers = 16;

  // ---- the link (the board calls these)
  void link_up(double now);    // connected: sends hello
  // lost: a turn ends here, timers keep ringing from what we know. `why` (the board's words: "wifi", "transport
  // errno 11", "server 1006", ...) and the memory and what was going on at that moment go in the next hello's
  // diag.drop (1.13), so the server's log says why a link ended.
  void link_down(double now, const std::string &why = "");
  // Every loop: the board's lowest internal RAM free since boot. When it goes lower, what was going on then (a turn,
  // a reply, music...) is kept for diag.heap_min_during (1.13): what took the memory.
  void note_heap_min(uint32_t heap_min, double now);
  void handle_text(std::string_view json, double now);
  void handle_audio(const uint8_t *data, size_t len);
  // Mic audio, 16 kHz mono, any length: sent as 20 ms frames while a turn is open, and from a wake until the
  // server opens the turn or gives it to another device (as turn 0, after the pre-roll); kept in the pre-roll
  // ring otherwise. The mic runs whenever the link is up and the device isn't muted.
  void mic(const int16_t *pcm, size_t n);
  // Every loop: send the next piece of a wake's pre-roll (at most kPumpSamples), so a wake never holds the main
  // loop for the whole 1.5 s of audio (75 TLS sends took 150+ ms, and the Satellite1's mute reading went stale).
  void pump_pre();
  // Once a second, and after events: ring due timers, report sound changes.
  void tick(double now);

  // ---- the board's inputs
  void wake(std::string_view word, double now);  // a microWakeWord detection ("stop" is the stop model)
  void action_press(double now);                 // the Action button, once
  void snooze(double now);                       // the Action button, twice
  void set_mute(bool muted, double now);
  void set_pairing(bool pairing) { this->pairing_ = pairing; }
  void set_offline(bool offline) { this->offline_ = offline; }

  // ---- sounds the board finished
  // `sha256` (64 hex) and `checked`: the worker already hashed the blob and checked its CRC, so the loop doesn't
  // go over megabytes again (#137). Without them (tests, an older caller) both are done here.
  void sound_fetched(const std::string &id, std::shared_ptr<uint8_t> blob, size_t len, double now,
                     const std::string &sha256 = "", bool checked = false);
  void sound_generated(const std::string &id, std::shared_ptr<int16_t> pcm, size_t n, double now);

  // ---- the board's music player changed (protocol 1.9): sent as media.state when it differs from the last one
  // sent. `error`: a short reason, with ERROR.
  void media_state(MediaState s, double now, const std::string &error = "");
  MediaState media() const { return this->media_; }
  int media_volume() const { return this->media_volume_; }
  // What the music's mixer input is turned down by, in dB: its volume (10 is 0 dB, each step down kMediaStepDb,
  // 0 silent) and, while a turn, a reply, a cue or a ring is on, the duck as well (music ducks, it isn't paused).
  static constexpr int kMediaStepDb = 3;
  static constexpr int kMediaSilentDb = 60;
  static constexpr int kMediaDuckDb = 20;
  int media_duck_db(double now) const;

  // Times the link came up since boot (sent in hello's diag: 1 on the first link).
  uint32_t links() const { return this->links_; }

  // ---- for the LEDs and the YAML
  LedState led_state(double now) const;
  // The urgent alert up on this device (the newest), or "" (protocol 1.7: alerts for the LED ring, #95).
  std::string urgent_alert(double now) const;
  bool turn_open() const { return this->turn_.has_value(); }
  Phase phase() const { return this->phase_; }
  bool ringing(double now) const { return !this->ringing_ids(now).empty() || this->mixer_.ringing(now); }
  bool wants_stop_word(double now) const;
  // While Homespeak's music plays (ducked under a reply or not), the stop word needs a clearly higher confidence: at
  // its own 0.5 a song, or the reply over it, set it off about once in 25 turns (Dec 25 2026). The YAML sets the
  // stop model's probability cutoff from this: stop_word_cutoff(its default).
  // Buffering counts: on a skip the old track can still be heard until the new one plays.
  bool strict_stop_word() const {
    return this->media_ == MediaState::PLAYING || this->media_ == MediaState::BUFFERING;
  }
  static uint8_t stop_word_cutoff(bool strict, uint8_t normal) {
    return strict && normal < kStrictStopCutoff ? kStrictStopCutoff : normal;
  }
  static constexpr uint8_t kStrictStopCutoff = 217;  // 0.85 (of 255), Okay Nabu's own; the stop model's is 0.5
  bool wants_duck(double now) const;
  bool timer_active(double now) const;
  LedTimer first_timer(double now) const;
  bool muted() const { return this->mute_; }
  bool connected() const { return this->connected_; }
  double server_offset() const { return this->clock_offset_; }
  const DeviceConfig &config() const { return this->config_; }
  std::vector<std::string> ringing_ids(double now) const;
  // Bumped whenever something the LEDs show may have changed.
  uint32_t revision() const { return this->revision_; }

  // Say the pairing code through the speaker ("Homespeak pairing code: 1 2 3 4 5 6").
  void say_code(std::string_view code);

 protected:
  bool send_(const std::string &json) { return this->io_.send_text(json); }
  void hello_();
  std::string activity_();  // what is going on now, for diag: "turn,reply,music", or "idle"
  void report_sound_(bool force, double now);
  void report_diag_(double now);
  void diag_soon_(const char *why, double now);
  std::string sound_report_json_(double now);
  void apply_config_(const void *json_object);
  void set_timers_(const void *json_array, double now);
  void set_phase_(Phase p, double now);
  void end_turn_(double now);
  void cancel_turn_(double now, const char *by);  // by: what ended it (stop_word, button), in turn_end (1.14)
  void stop_alert_(double now);
  void make_room_(const std::string &incoming, size_t size);
  void play_sound_(const std::string &id, std::optional<int> volume, std::optional<double> minutes, double now);
  void chime_();
  void update_mic_();
  void update_ring_hold_(double now);
  void update_hush_(double now);
  void stop_pre_();
  void send_mic_(const int16_t *pcm, size_t n, uint8_t turn);
  void drain_pre_(size_t most);
  void changed_() { this->revision_++; }

  SatelliteIO &io_;
  Mixer &mixer_;
  const Assets &assets_;
  std::string fw_ = "satellite1-dev";
  std::string board_;
  std::string variant_ = "std";
  std::vector<std::string> wake_words_;
  bool aec_ = false;

  bool connected_ = false;
  uint32_t links_ = 0;
  bool pairing_ = false;
  bool offline_ = true;
  bool mute_ = false;
  std::optional<uint8_t> turn_;
  bool alert_turn_ = false;
  Phase phase_ = Phase::IDLE;
  uint16_t mic_seq_ = 0;
  MicFramer framer_;
  void alloc_pre_();
  int16_t *pre_ = nullptr;    // the pre-roll ring (kPreSamples), or nullptr: no pre-roll
  bool pre_tried_ = false;    // alloc_pre_ ran (once, before the first hello)
  size_t pre_head_ = 0;       // where the next sample goes
  size_t pre_len_ = 0;        // samples held
  size_t own_tail_ = 0;       // idle mic samples still to skip after the device's own speech or cue (#142)
  size_t pre_tail_ = 0;       // while sending a pre-roll: where its next unsent sample is
  bool renumber_pending_ = false;  // turn_start came while a pre-roll was going out: renumber once it is out
  size_t pre_backlog_ = 0;    // while sending a pre-roll: samples in the ring not sent yet (new mic audio queues behind)
  bool pre_streaming_ = false;  // a wake was sent: mic audio goes out as turn 0 until turn_start or turn_reject
  double clock_offset_ = 0.0;  // server time - local time
  bool clock_known_ = false;   // clock_offset_ is real: a welcome, or a restore against the wall clock
  bool clock_from_wall_ = false;  // ...from the wall clock (no welcome since the restart): it follows the wall clock
  std::optional<double> wall_offset_;  // server time - wall time (whole seconds), kept across restarts
  std::string saved_;          // the last state_blob handed to save_state
  bool restoring_ = false;     // inside restore: nothing is saved until it is whole
  void sync_wall_(double now, bool save = true);
  void persist_();
  DeviceConfig config_;
  double waking_until_ = 0.0;
  bool chimed_ = false;  // this wake already chimed
  double error_until_ = 0.0;

  struct Notice {
    std::string severity;
    double expires_at = 0.0;  // server clock, 0: none
    uint32_t seq = 0;         // the order they came in
  };
  std::map<std::string, Notice> notices_;
  uint32_t notice_seq_ = 0;
  double doorbell_until_ = 0.0;
  void doorbell_(double now);

  std::map<std::string, TimerInfo> timers_;
  std::vector<std::string> timer_order_;
  std::set<std::string> rung_;      // timers this device rang
  std::set<std::string> silenced_;  // stopped here (the server is told)
  bool pending_snooze_ = false;
  bool was_ringing_ = false;

  // sleep sounds
  struct Held {
    std::shared_ptr<uint8_t> blob;
    size_t len = 0;
    NsndHeader header;
    std::string hash;
    double used = 0.0;  // last played (or fetched), for make_room_
  };
  std::map<std::string, Held> held_;
  std::map<std::string, std::pair<std::shared_ptr<int16_t>, size_t>> generated_;
  struct PendingPlay {
    std::string id;
    std::optional<int> volume;
    std::optional<double> minutes;
  };
  std::optional<PendingPlay> pending_play_;
  std::string last_sound_report_;
  bool last_playing_ = false;    // the last sound.state sent said a sound was playing
  double next_diag_at_ = 0.0;    // when the next `diag` goes (0: not linked)
  struct Drop {
    std::string why;
    std::string during;
    double at = 0.0;  // uptime, s
    uint32_t heap_free = 0, heap_min = 0, heap_largest = 0;
  };
  std::optional<Drop> drop_;   // the last link's end, for the next hello (then cleared)
  uint32_t heap_low_ = UINT32_MAX;  // the lowest heap_min seen by note_heap_min
  std::string heap_low_during_;
  double heap_low_at_ = 0.0;
  std::string diag_why_ = "periodic";
  // music (1.9)
  MediaCaps media_caps_;
  MediaState media_ = MediaState::STOPPED;
  int media_volume_ = 4;  // 0..10, what the server last set
  double media_since_ = 0.0;  // when the last media.play came (a stream that never starts is an error)
  std::string media_url_;     // the last media.play's URL, for its one retry
  bool media_retry_ = false;  // that retry is still to come if the player stays idle
  double board_idle_since_ = -1.0;  // since when the board's player has said IDLE (-1: it hasn't)
  std::string last_media_report_;
  void report_media_(const std::string &error = "");
  uint32_t revision_ = 0;
};

const char *phase_name(Phase p);

}  // namespace hs_core
