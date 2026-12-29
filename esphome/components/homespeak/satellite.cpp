// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#include "satellite.h"

#include <ArduinoJson.h>

#include <algorithm>
#include <cmath>
#include <cstring>

#include "pairing.h"
#include "sha256.h"

namespace hs_core {

const char *phase_name(Phase p) {
  switch (p) {
    case Phase::IDLE:
      return "idle";
    case Phase::LISTENING:
      return "listening";
    case Phase::THINKING:
      return "thinking";
    case Phase::SPEAKING:
      return "speaking";
    case Phase::ALERT:
      return "alert";
    case Phase::FOLLOW_UP:
      return "follow_up";
  }
  return "?";
}

namespace {
std::string str(JsonVariantConst v) {
  const char *s = v.as<const char *>();
  return s != nullptr ? std::string(s) : std::string();
}

// "Hey Jarvis" -> "hey_jarvis", as the wake words the server knows.
std::string word_id(std::string_view w) {
  std::string s;
  for (char c : w) {
    if (c >= 'A' && c <= 'Z')
      s.push_back(static_cast<char>(c - 'A' + 'a'));
    else if (c == ' ' || c == '-')
      s.push_back('_');
    else
      s.push_back(c);
  }
  return s;
}

std::string to_json(const JsonDocument &doc) {
  std::string out;
  serializeJson(doc, out);
  return out;
}
}  // namespace

Satellite::Satellite(SatelliteIO &io, Mixer &mixer, const Assets &assets)
    : io_(io), mixer_(mixer), assets_(assets) {}

Satellite::~Satellite() {
  if (this->pre_ != nullptr)
    this->io_.free_big(this->pre_);
}

// The pre-roll ring, once, before the first hello says whether there is one. A board without the memory goes on
// without pre-roll rather than failing (an allocation that aborted on the first idle mic frame boot-looped the
// Satellite1 on build d1d1b49).
void Satellite::alloc_pre_() {
  if (this->pre_tried_)
    return;
  this->pre_tried_ = true;
  this->pre_ = static_cast<int16_t *>(this->io_.alloc_big(kPreSamples * sizeof(int16_t)));
  if (this->pre_ != nullptr) {
    std::memset(this->pre_, 0, kPreSamples * sizeof(int16_t));
    this->io_.log(1, "pre-roll on: a 1.5 s ring (48 KB) in PSRAM");
  } else {
    this->io_.log(2, "pre-roll off: no PSRAM for its 48 KB ring; the mic opens at turn_start");
  }
}

// ------------------------------------------------------------------------------------------------------------ link
void Satellite::link_up(double now) {
  this->connected_ = true;
  this->offline_ = false;
  this->links_++;
  this->alloc_pre_();
  this->hello_();  // carries the health: the next `diag` is a period away
  this->next_diag_at_ = now + kDiagS;
  this->diag_why_ = "periodic";
  this->update_mic_();
  this->report_sound_(true, now);
  this->changed_();
}

void Satellite::link_down(double now, const std::string &why) {
  if (this->connected_) {
    Drop d;
    d.why = why.empty() ? "unknown" : why.substr(0, 96);
    d.during = this->activity_();
    d.at = now;
    DeviceDiag h;
    if (this->io_.diag(h)) {
      d.heap_free = h.heap_free;
      d.heap_min = h.heap_min;
      d.heap_largest = h.heap_largest;
    }
    this->drop_ = d;
  }
  this->connected_ = false;
  this->offline_ = true;
  this->next_diag_at_ = 0.0;
  if (this->media_ != MediaState::STOPPED) {
    // the stream is the server's (its relay ends with the link): a relinked device plays nothing until told
    this->io_.media_stop();
    this->media_ = MediaState::STOPPED;
  }
  this->media_retry_ = false;
  this->last_media_report_.clear();
  if (this->turn_)
    this->end_turn_(now);
  this->waking_until_ = 0.0;
  this->stop_pre_();
  this->update_hush_(now);  // a wake still waiting for turn_start: the sleep sound comes back
  this->update_ring_hold_(now);  // and a ring it held sounds again
  this->update_mic_();
  this->changed_();
}

// 1.13: what was going on when internal RAM was at its lowest since boot (as far as note_heap_min saw it)
static void put_low(JsonObject diag, uint32_t low, const std::string &during, double at) {
  if (low == UINT32_MAX || during.empty())
    return;
  diag["heap_min_during"] = during;
  diag["heap_min_at_s"] = static_cast<uint32_t>(at);
}

std::string Satellite::activity_() {
  std::string out;
  auto add = [&out](const char *w) {
    if (!out.empty())
      out += ",";
    out += w;
  };
  if (this->turn_)
    add("turn");
  if (this->mixer_.speech_pending_s() > 0.0)
    add("reply");
  if (this->media_ == MediaState::PLAYING || this->media_ == MediaState::BUFFERING)
    add("music");
  if (this->mixer_.playing())
    add("sound");
  if (this->pending_play_)
    add("fetch");
  if (!this->connected_)
    add("offline");
  return out.empty() ? "idle" : out;
}

void Satellite::note_heap_min(uint32_t heap_min, double now) {
  if (heap_min >= this->heap_low_)
    return;
  this->heap_low_ = heap_min;
  this->heap_low_during_ = this->activity_();
  this->heap_low_at_ = now;
}

// The board's health as hello's `diag` (1.3) and the `diag` message's (1.10).
static void put_diag(JsonObject diag, const DeviceDiag &d, uint32_t links) {
  if (d.rssi.has_value())
    diag["rssi"] = *d.rssi;
  if (!d.bssid.empty())
    diag["bssid"] = d.bssid;
  if (d.channel > 0)
    diag["channel"] = d.channel;
  if (!d.reset.empty())
    diag["reset"] = d.reset;
  diag["uptime_s"] = d.uptime_s;
  diag["heap_free"] = d.heap_free;
  diag["heap_min"] = d.heap_min;
  if (d.heap_largest > 0)
    diag["heap_largest"] = d.heap_largest;
  diag["psram_free"] = d.psram_free;
  diag["wifi_drops"] = d.wifi_drops;
  diag["links"] = links;
}

void Satellite::hello_() {
  JsonDocument doc;
  doc["t"] = "hello";
  JsonObject proto = doc["proto"].to<JsonObject>();
  proto["major"] = kProtoMajor;
  proto["minor"] = kProtoMinor;
  doc["fw"] = this->fw_;
  if (!this->board_.empty()) {
    doc["board"] = this->board_;
    doc["variant"] = this->variant_;
  }
  doc["mute"] = this->mute_;
  JsonObject caps = doc["caps"].to<JsonObject>();
  JsonArray ww = caps["wake_words"].to<JsonArray>();
  for (const auto &w : this->wake_words_)
    ww.add(w);
  ww.add("push_to_talk");
  JsonArray sounds = caps["sounds"].to<JsonArray>();
  for (const auto &kv : this->held_) {
    JsonObject s = sounds.add<JsonObject>();
    s["id"] = kv.first;
    s["hash"] = kv.second.hash;
  }
  JsonArray gen = caps["generated"].to<JsonArray>();
  for (const auto &g : generated_ids())
    gen.add(g);
  caps["speaker"] = true;
  caps["aec"] = this->aec_;
  caps["display"] = false;
  caps["notices"] = true;  // 1.7: alerts and the doorbell, for the LED ring (#95)
  // How much reply audio the device can hold, so the server may send that much ahead and ride out a Wi-Fi stall.
  caps["playout_s"] = this->mixer_.speech_capacity_s();
  DeviceDiag d;
  if (this->io_.diag(d)) {
    JsonObject diag = doc["diag"].to<JsonObject>();
    put_diag(diag, d, this->links_);
    put_low(diag, this->heap_low_, this->heap_low_during_, this->heap_low_at_);
    if (this->drop_) {  // 1.13: why the last link ended
      JsonObject drop = diag["drop"].to<JsonObject>();
      drop["why"] = this->drop_->why;
      drop["during"] = this->drop_->during;
      drop["at_s"] = static_cast<uint32_t>(this->drop_->at);
      drop["heap_free"] = this->drop_->heap_free;
      drop["heap_min"] = this->drop_->heap_min;
      if (this->drop_->heap_largest > 0)
        drop["heap_largest"] = this->drop_->heap_largest;
      this->drop_.reset();
    }
  }
  if (this->pre_ != nullptr)
    caps["preroll"] = true;  // 1.4: a wake carries pre_ms and its audio follows as turn 0
  if (this->media_caps_.enabled()) {  // 1.9: the board's media player plays music (D120)
    JsonObject media = caps["media"].to<JsonObject>();
    JsonArray f = media["formats"].to<JsonArray>();
    for (const auto &x : this->media_caps_.formats)
      f.add(x);
    JsonArray r = media["rates"].to<JsonArray>();
    for (int x : this->media_caps_.rates)
      r.add(x);
    media["channels"] = this->media_caps_.channels;
    media["buffer_s"] = this->media_caps_.buffer_s;
    if (this->media_caps_.max_kbps > 0)
      media["max_kbps"] = this->media_caps_.max_kbps;
  }
  JsonObject sound = doc["sound"].to<JsonObject>();
  sound["playing"] = this->mixer_.playing();
  const std::string sid = this->mixer_.sound_id();
  if (sid.empty())
    sound["sound"] = nullptr;
  else
    sound["sound"] = sid;
  sound["volume"] = this->mixer_.volume();
  sound["ends_at"] = nullptr;
  this->send_(to_json(doc));
}

// ------------------------------------------------------------------------------------------------------ from server
void Satellite::handle_text(std::string_view json, double now) {
  JsonDocument doc;
  if (deserializeJson(doc, json.data(), json.size()) != DeserializationError::Ok || !doc.is<JsonObject>()) {
    this->io_.log(2, "bad message from the server");
    return;
  }
  const std::string t = str(doc["t"]);
  if (t == "ping") {
    this->send_("{\"t\":\"pong\"}");
  } else if (t == "welcome") {
    JsonVariantConst proto = doc["proto"];
    if (proto["major"].is<int>() && proto["major"].as<int>() != kProtoMajor)
      this->io_.log(2, "the server speaks another protocol major; it will close the link");
    if (doc["server_time"].is<double>())
      this->clock_offset_ = doc["server_time"].as<double>() - now;
    this->clock_known_ = true;
    this->clock_from_wall_ = false;
    this->sync_wall_(now, false);  // saved with the timers just below
    JsonVariantConst cfg = doc["config"];
    this->apply_config_(&cfg);
    JsonVariantConst timers = doc["timers"];
    this->set_timers_(&timers, now);
    this->notices_.clear();  // the server sends what is up after the welcome: one acknowledged meanwhile is gone
    this->changed_();
    if (this->pending_snooze_) {
      this->pending_snooze_ = !this->send_("{\"t\":\"timer.snooze\"}");
    } else if (!this->silenced_.empty()) {
      JsonDocument m;  // stopped here while the server couldn't hear it
      m["t"] = "timer.stop";
      JsonArray ids = m["ids"].to<JsonArray>();
      for (const auto &id : this->silenced_)
        ids.add(id);
      this->send_(to_json(m));
    }
    this->persist_();  // a snooze from before is told now
    this->io_.log(1, "welcome: on Homespeak");
  } else if (t == "config") {
    JsonVariantConst cfg = doc["config"];
    this->apply_config_(&cfg);
  } else if (t == "turn_start") {
    this->turn_ = static_cast<uint8_t>(doc["turn"].as<int>() & 0xFF);
    this->alert_turn_ = doc["alert"].as<bool>();
    if (this->pre_backlog_ > 0) {
      // what is left of the pre-roll still goes first, as turn 0, at pump_pre's pace (and the audio queued behind
      // it); the turn's own numbering starts once it is out
      this->renumber_pending_ = true;
    } else {
      this->mic_seq_ = 0;
      this->framer_.reset();
    }
    this->waking_until_ = 0.0;
    this->chimed_ = false;
    this->pre_streaming_ = false;  // from here the frames carry the turn's number
    this->pre_len_ = 0;
    this->update_mic_();
    this->set_phase_(this->alert_turn_ ? Phase::ALERT : Phase::LISTENING, now);
  } else if (t == "alert") {
    if (this->turn_)
      this->waking_until_ = 0.0;  // what was said wasn't for the ring: it sounds again now
    this->set_phase_(Phase::ALERT, now);
  } else if (t == "listening") {
    if (this->turn_)
      this->waking_until_ = 0.0;  // the turn holds the ring from here
    this->set_phase_(Phase::LISTENING, now);
  } else if (t == "thinking") {
    this->set_phase_(Phase::THINKING, now);
  } else if (t == "speaking") {
    this->set_phase_(Phase::SPEAKING, now);
  } else if (t == "reply_end") {
    if (this->turn_)
      this->set_phase_(Phase::FOLLOW_UP, now);
  } else if (t == "turn_end") {
    if (!this->turn_ || !doc["turn"].is<int>() || (doc["turn"].as<int>() & 0xFF) == *this->turn_)
      this->end_turn_(now);
  } else if (t == "turn_reject") {
    this->io_.log(1, "another device answered (" + str(doc["reason"]) + ")");
    this->waking_until_ = 0.0;
    this->chimed_ = false;
    this->stop_pre_();
    this->end_turn_(now);
  } else if (t == "turn_error") {
    this->io_.log(2, "the turn failed (" + str(doc["reason"]) + ")");
    this->error_until_ = now + kErrorS;
    this->changed_();
  } else if (t == "stop_playback") {
    this->mixer_.clear_speech();
  } else if (t == "timers") {
    JsonVariantConst list = doc["list"];
    this->set_timers_(&list, now);
  } else if (t == "notice") {
    const std::string id = str(doc["id"]);
    if (id.empty())
      return;
    Notice n;
    n.severity = doc["severity"].is<const char *>() ? str(doc["severity"]) : "normal";
    n.expires_at = doc["expires_at"].is<double>() ? doc["expires_at"].as<double>() : 0.0;
    n.seq = ++this->notice_seq_;
    if (n.severity != "urgent") {  // the ring shows only urgent alerts: the others aren't kept (nor push one out)
      if (this->notices_.erase(id) > 0)
        this->changed_();
      return;
    }
    this->notices_[id] = n;
    if (this->notices_.size() > 16) {  // never a pile: the oldest urgent one goes
      auto oldest = this->notices_.begin();
      for (auto it = this->notices_.begin(); it != this->notices_.end(); ++it)
        if (it->second.seq < oldest->second.seq)
          oldest = it;
      this->notices_.erase(oldest);
    }
    this->changed_();
  } else if (t == "notice.close") {
    if (this->notices_.erase(str(doc["id"])) > 0)
      this->changed_();
  } else if (t == "doorbell") {
    this->doorbell_(now);
  } else if (t == "sound.play") {
    std::optional<int> vol;
    std::optional<double> minutes;
    if (doc["volume"].is<int>())
      vol = doc["volume"].as<int>();
    if (doc["minutes"].is<double>())
      minutes = doc["minutes"].as<double>();
    this->play_sound_(str(doc["sound"]), vol, minutes, now);
  } else if (t == "sound.stop") {
    this->pending_play_.reset();
    this->mixer_.stop();
    this->report_sound_(true, now);
  } else if (t == "sound.volume") {
    this->mixer_.set_volume(doc["level"].as<int>());
    this->report_sound_(true, now);
  } else if (t == "media.play") {
    // 1.9: the URL is checked by the board against the host it connected to (media_url_ok)
    const std::string url = str(doc["url"]);
    if (url.empty() || !this->media_caps_.enabled()) {
      this->io_.log(2, "media.play without a URL, or no music here");
      return;
    }
    this->media_ = MediaState::BUFFERING;
    this->media_since_ = now;
    this->media_url_ = url;
    this->media_retry_ = true;
    this->board_idle_since_ = -1.0;
    this->changed_();
    this->io_.media_play(url);
    if (this->media_ == MediaState::BUFFERING)  // the board may have refused it (another host): ERROR, said
      this->report_media_();
  } else if (t == "media.pause") {
    this->media_retry_ = false;
    if (this->media_ == MediaState::PLAYING || this->media_ == MediaState::BUFFERING)
      this->io_.media_pause();
  } else if (t == "media.resume") {
    if (this->media_ == MediaState::PAUSED)
      this->io_.media_resume();
  } else if (t == "media.stop") {
    this->media_retry_ = false;
    this->io_.media_stop();
    if (this->media_ == MediaState::PLAYING)
      this->diag_soon_("music_stopped", now);
    if (this->media_ != MediaState::STOPPED) {
      this->media_ = MediaState::STOPPED;
      this->changed_();
      this->report_media_();
    }
  } else if (t == "media.volume") {
    if (doc["level"].is<int>()) {
      this->media_volume_ = std::max(0, std::min(10, doc["level"].as<int>()));
      this->report_media_();
      this->changed_();  // the YAML sets the music input's level (media_duck_db)
    }
  } else if (t == "sound.fetch") {
    const std::string id = str(doc["id"]);
    if (!valid_sound_id(id)) {
      this->io_.log(2, "sound.fetch with a bad id");
      return;
    }
    JsonVariantConst tp = doc["then_play"];
    if (tp.is<JsonObjectConst>()) {
      PendingPlay p;
      p.id = str(tp["sound"]).empty() ? id : str(tp["sound"]);
      if (tp["volume"].is<int>())
        p.volume = tp["volume"].as<int>();
      if (tp["minutes"].is<double>())
        p.minutes = tp["minutes"].as<double>();
      this->pending_play_ = p;
    }
    const size_t size = doc["size"].is<size_t>() ? doc["size"].as<size_t>() : 0;
    if (size > kHeldBudget) {
      this->io_.log(2, id + " is too big to keep");
      this->sound_fetched(id, nullptr, 0, now);
      return;
    }
    this->make_room_(id, size);
    // 1.8: the whole sha256 when the server sends it; the 16-hex `hash` from an older server
    const std::string sha = str(doc["sha256"]);
    this->io_.fetch_sound(id, str(doc["url"]), sha.empty() ? str(doc["hash"]) : sha);
  }
  // Anything else (pong, the screen's messages, newer ones) is ignored, as the protocol says.
}

void Satellite::apply_config_(const void *json_object) {
  JsonVariantConst cfg = *static_cast<const JsonVariantConst *>(json_object);
  if (!cfg.is<JsonObjectConst>())
    return;
  if (cfg["follow_up_s"].is<double>())
    this->config_.follow_up_s = cfg["follow_up_s"].as<double>();
  if (cfg["duck_db"].is<float>()) {
    this->config_.duck_db = cfg["duck_db"].as<float>();
    this->mixer_.set_duck_db(this->config_.duck_db);
  }
  if (cfg["min_wake_score"].is<float>())
    this->config_.min_wake_score = cfg["min_wake_score"].as<float>();
  JsonVariantConst ws = cfg["wake_sound"];
  if (ws.is<JsonObjectConst>()) {
    this->config_.wake_sound = str(ws["sound"]);
    this->config_.wake_volume = std::max(0, std::min(8, ws["volume"].as<int>()));
  } else {
    this->config_.wake_sound = "off";  // a server before 1.2: no chime
    this->config_.wake_volume = 0;
  }
}

void Satellite::set_timers_(const void *json_array, double now) {
  JsonVariantConst list = *static_cast<const JsonVariantConst *>(json_array);
  this->timers_.clear();
  this->timer_order_.clear();
  if (list.is<JsonArrayConst>()) {
    for (JsonVariantConst v : list.as<JsonArrayConst>()) {
      TimerInfo t;
      t.id = str(v["id"]);
      if (t.id.empty() || this->timers_.count(t.id))
        continue;
      t.kind = str(v["kind"]);
      t.name = str(v["name"]);
      t.ends_at = v["ends_at"].as<double>();
      t.duration_s = v["duration_s"].as<double>();
      t.ringing = v["ringing"].as<bool>();
      this->timer_order_.push_back(t.id);
      this->timers_[t.id] = t;
    }
  }
  for (auto it = this->rung_.begin(); it != this->rung_.end();)
    it = this->timers_.count(*it) ? std::next(it) : this->rung_.erase(it);
  for (auto it = this->silenced_.begin(); it != this->silenced_.end();)
    it = this->timers_.count(*it) ? std::next(it) : this->silenced_.erase(it);
  if (this->mixer_.ringing(now) && this->ringing_ids(now).empty()) {
    this->mixer_.stop_ring();  // stopped elsewhere (voice, a tool, the screen) or cancelled
    this->io_.log(1, "ring stopped (server)");
  }
  this->persist_();
  this->changed_();
}

// ------------------------------------------------------------------------------------- kept across restarts (#28)
static constexpr double kWallSlackS = 2.0;  // the kept server-minus-wall offset is rewritten only past this drift
static constexpr size_t kKeptNameMax = 64;

std::string Satellite::state_blob() const {
  JsonDocument d;
  d["v"] = 1;
  if (this->wall_offset_)
    d["wall_offset"] = *this->wall_offset_;
  JsonArray ts = d["timers"].to<JsonArray>();
  size_t n = 0;
  for (const auto &id : this->timer_order_) {
    auto it = this->timers_.find(id);
    if (it == this->timers_.end())
      continue;
    if (n++ >= kMaxKeptTimers)
      break;
    const TimerInfo &t = it->second;
    JsonObject o = ts.add<JsonObject>();
    o["id"] = t.id;
    o["kind"] = t.kind;
    o["name"] = t.name.substr(0, kKeptNameMax);
    o["ends_at"] = t.ends_at;
    o["duration_s"] = t.duration_s;
    if (t.ringing)
      o["ringing"] = true;
  }
  JsonArray s = d["silenced"].to<JsonArray>();
  for (const auto &id : this->silenced_)
    s.add(id);
  if (this->pending_snooze_)
    d["snooze"] = true;  // snoozed offline: the server hears timer.snooze, not timer.stop, after the welcome
  return to_json(d);
}

void Satellite::persist_() {
  if (this->restoring_)
    return;
  std::string b = this->state_blob();
  if (b == this->saved_)
    return;
  this->saved_ = std::move(b);
  this->io_.save_state(this->saved_);
}

void Satellite::restore(std::string_view blob, double now) {
  if (blob.empty())
    return;
  JsonDocument d;
  if (deserializeJson(d, blob.data(), blob.size()) != DeserializationError::Ok || !d.is<JsonObject>() ||
      d["v"].as<int>() != 1) {
    this->io_.log(2, "the kept timers can't be read; starting without them");
    return;
  }
  this->restoring_ = true;
  this->saved_ = std::string(blob);
  if (d["wall_offset"].is<double>())
    this->wall_offset_ = d["wall_offset"].as<double>();
  JsonVariantConst ts = d["timers"];
  this->set_timers_(&ts, now);
  JsonVariantConst s = d["silenced"];
  if (s.is<JsonArrayConst>())
    for (JsonVariantConst v : s.as<JsonArrayConst>())
      if (this->timers_.count(str(v)))
        this->silenced_.insert(str(v));
  this->pending_snooze_ = d["snooze"].as<bool>();
  this->restoring_ = false;
  this->io_.log(1, "kept " + std::to_string(this->timers_.size()) + " timer(s) from before the restart");
  this->sync_wall_(now);
  this->persist_();
}

// The kept offset follows the server clock while it is known; after a restart it is how the server clock comes
// back, as soon as the board has a wall clock.
void Satellite::sync_wall_(double now, bool save) {
  const auto wall = this->io_.wall_time();
  if (!wall)
    return;
  if (this->clock_known_ && this->clock_from_wall_) {
    // no server since the restart: the wall clock is the only source, so a correction (SNTP after the RTC) moves
    // the server clock with it; the kept offset stays what the server last said
    this->clock_offset_ = *wall + *this->wall_offset_ - now;
  } else if (this->clock_known_) {
    const double off = std::round(now + this->clock_offset_ - *wall);
    if (!this->wall_offset_ || std::fabs(off - *this->wall_offset_) >= kWallSlackS) {
      this->wall_offset_ = off;
      if (save)
        this->persist_();
    }
  } else if (this->wall_offset_) {
    this->clock_offset_ = *wall + *this->wall_offset_ - now;
    this->clock_known_ = true;
    this->clock_from_wall_ = true;
    if (!this->timers_.empty())
      this->io_.log(1, "the clock is back (wall clock and the kept offset): kept timers ring on time");
    this->changed_();
  }
}

void Satellite::handle_audio(const uint8_t *data, size_t len) {
  AudioFrame f;
  if (!parse_frame(data, len, f) || f.kind != kKindSpeaker)
    return;
  if (f.turn != 0 && (!this->turn_ || *this->turn_ != f.turn))
    return;  // a closed turn's reply
  this->mixer_.add_speech(f.pcm, f.samples);
}

// ------------------------------------------------------------------------------------------------------------- mic
void Satellite::mic(const int16_t *pcm, size_t n) {
  if (this->mute_ || !this->connected_)
    return;
  if (this->pre_backlog_ > 0) {
    // a pre-roll is still going out (pump_pre): this audio queues behind it in the ring, so the order holds
    for (size_t i = 0; i < n; i++) {
      this->pre_[this->pre_head_] = pcm[i];
      this->pre_head_ = (this->pre_head_ + 1) % kPreSamples;
    }
    if (this->pre_backlog_ + n > kPreSamples) {  // a stalled link: the oldest unsent audio is dropped
      this->pre_tail_ = this->pre_head_;
      this->pre_backlog_ = kPreSamples;
    } else {
      this->pre_backlog_ += n;
    }
    return;
  }
  if (!this->turn_ && !this->pre_streaming_) {
    // idle: keep the last kPreSamples for the next wake (nothing, without the ring)
    if (this->pre_ == nullptr)
      return;
    // not while the device's own speech or a cue plays, nor kOwnVoiceTailSamples after (#142): the ring starts
    // again from there, so the next wake's pre-roll never holds the device's own words
    if (this->mixer_.speech_pending_s() > 0.0 || this->mixer_.cue_playing()) {
      this->own_tail_ = kOwnVoiceTailSamples;
    } else if (this->own_tail_ > 0) {
      const size_t k = std::min(this->own_tail_, n);
      this->own_tail_ -= k;
      pcm += k;
      n -= k;
    }
    if (this->own_tail_ > 0) {
      this->pre_len_ = 0;
      return;
    }
    for (size_t i = 0; i < n; i++) {
      this->pre_[this->pre_head_] = pcm[i];
      this->pre_head_ = (this->pre_head_ + 1) % kPreSamples;
    }
    this->pre_len_ = std::min(kPreSamples, this->pre_len_ + n);
    return;
  }
  this->send_mic_(pcm, n, this->turn_ ? *this->turn_ : 0);  // 0: a wake's audio before the turn is decided
}

void Satellite::send_mic_(const int16_t *pcm, size_t n, uint8_t turn) {
  this->framer_.push(pcm, n, [this, turn](const int16_t *frame) {
    uint8_t buf[kMicFrameBytes];
    this->mic_seq_ = static_cast<uint16_t>(this->mic_seq_ + 1);
    pack_mic_frame(turn, this->mic_seq_, frame, buf);
    this->io_.send_binary(buf, sizeof(buf));
  });
}

void Satellite::pump_pre() {
  // no faster than the link's send queue takes it: what doesn't fit stays in the ring for the next loop
  const size_t room = this->io_.send_room();
  const size_t frames = room == SIZE_MAX ? SIZE_MAX : room / kMicFrameBytes;
  if (frames == 0)
    return;
  this->drain_pre_(frames >= kPumpSamples / kFrameSamples ? kPumpSamples : frames * kFrameSamples);
}

void Satellite::drain_pre_(size_t most) {
  while (this->pre_backlog_ > 0 && most > 0) {
    // straight from the ring (no copy, so nothing to allocate here)
    const size_t k = std::min({this->pre_backlog_, kPreSamples - this->pre_tail_, most});
    const size_t at = this->pre_tail_;
    this->pre_tail_ = (this->pre_tail_ + k) % kPreSamples;
    this->pre_backlog_ -= k;
    most -= k;
    this->send_mic_(this->pre_ + at, k, 0);  // the wake's audio, and what queued behind it: turn 0
  }
  if (this->pre_backlog_ == 0 && this->renumber_pending_) {
    // the pre-roll is out and turn_start came meanwhile: from here the frames carry the turn's number
    this->renumber_pending_ = false;
    this->mic_seq_ = 0;
    this->framer_.reset();
  }
}

// The mic runs whenever it could be needed: the link is up and the device isn't muted (the ring needs it idle).
// Without the ring, only while a turn is open (as before 1.4).
void Satellite::update_mic_() {
  this->io_.set_mic(this->connected_ && !this->mute_ && (this->pre_ != nullptr || this->turn_.has_value()));
}

void Satellite::stop_pre_() {
  this->pre_backlog_ = 0;
  if (this->renumber_pending_) {
    this->renumber_pending_ = false;
    this->mic_seq_ = 0;
  }
  this->pre_streaming_ = false;
  this->pre_len_ = 0;
  this->framer_.reset();
}

// ----------------------------------------------------------------------------------------------------------- turns
// The sleep sound is silent from a wake (sent, waiting for turn_start) until the turn ends, as music is turned down
// (wants_duck): someone is talking, and a broadband sound only ducked was still loud enough in the mic to take the
// start of "stop the sound" with it (item 264). It comes back after, unless the turn stopped it.
void Satellite::update_hush_(double now) {
  this->mixer_.set_hush(this->turn_.has_value() || this->waking_until_ > now);
}

// The ring sounds while idle or while an alert turn waits for "stop"; it holds while someone talks, and from a wake
// word until the turn it starts (or the alert turn's listening) takes over, kWakingS at most.
void Satellite::update_ring_hold_(double now) {
  this->mixer_.hold_ring((this->phase_ != Phase::IDLE && this->phase_ != Phase::ALERT) || this->waking_until_ > now);
}

void Satellite::set_phase_(Phase p, double now) {
  this->phase_ = p;
  this->mixer_.set_duck(p != Phase::IDLE, now);
  this->update_hush_(now);
  this->update_ring_hold_(now);
  this->changed_();
}

void Satellite::end_turn_(double now) {
  // a turn that played something (a reply, a filler, an alert): its tail may still be in the board's output
  // buffers though the mixer has none left, so the idle ring waits it out too (#142)
  if (this->phase_ != Phase::IDLE && this->phase_ != Phase::LISTENING)
    this->own_tail_ = kOwnVoiceTailSamples;
  this->turn_.reset();
  this->alert_turn_ = false;
  this->waking_until_ = 0.0;  // a wake word in the alert turn holds the ring only until the turn moves on
  this->stop_pre_();  // the ring starts again from now: nothing of the turn is sent with the next wake
  this->update_mic_();  // without the ring, the mic stops with the turn
  this->set_phase_(Phase::IDLE, now);
}

void Satellite::cancel_turn_(double now, const char *by) {
  if (!this->turn_)
    return;
  JsonDocument m;
  m["t"] = "turn_end";
  m["turn"] = *this->turn_;
  m["reason"] = "cancelled";
  m["by"] = by;  // 1.14: what ended it here (stop_word, button), so the server's log can say
  this->send_(to_json(m));
  this->mixer_.clear_speech();
  this->end_turn_(now);
}

// ------------------------------------------------------------------------------------------------- board's inputs
void Satellite::wake(std::string_view word, double now) {
  const std::string w = word_id(word);
  if (w == "stop") {  // the stop model: stop a ring, or the reply, with no wake word
    if (this->ringing(now)) {
      this->stop_alert_(now);
    } else if (this->turn_ && (this->phase_ == Phase::SPEAKING || this->phase_ == Phase::THINKING)) {
      this->cancel_turn_(now, "stop_word");
    }
    return;
  }
  if (this->mute_)
    return;
  if (this->ringing(now)) {
    // A wake while something rings holds the ring (#90, the bench run of Dec 28): what follows is for it ("add a
    // minute", "snooze", "stop"). The alert turn that waits for "stop" hears it, the mic already open; with none
    // open, the wake starts a turn as any wake does, and the server's turn acts on the ring. The ring sounds
    // again if nothing comes of it. In a normal turn the ring is held already and the turn hears what is said.
    // Offline there is nobody to hear it: the wake stops the ring as before (no chime).
    if (!this->connected_) {
      this->stop_alert_(now);
      return;
    }
    if (this->turn_ && this->alert_turn_) {
      this->waking_until_ = now + kWakingS;
      this->update_ring_hold_(now);
      this->io_.log(1, "ring held (wake word): listening for what is said to it");
      this->changed_();
      return;
    }
  }
  if (this->turn_)
    return;
  if (!this->connected_) {
    this->io_.log(2, "wake word heard but there's no link to Homespeak");
    this->error_until_ = now + kErrorS;
    this->changed_();
    return;
  }
  const bool ptt = w == "push_to_talk";
  const float score = ptt ? 1.0f : kWakeScore;
  JsonDocument m;
  m["t"] = "wake";
  m["word"] = w;
  m["score"] = score;
  m["at"] = static_cast<int64_t>(now * 1000.0);
  // The pre-roll (1.4): the ring's audio up to now (the wake word and anything said straight after it) follows
  // as turn 0, then the live mic, until turn_start or turn_reject. Push-to-talk sends none of what came before
  // the press. A second wake while streaming sends no second pre-roll.
  const bool flush = this->pre_ != nullptr && !this->pre_streaming_;
  const size_t pre = flush && !ptt ? this->pre_len_ : 0;
  if (flush)
    m["pre_ms"] = static_cast<int>(pre / 16);
  if (!this->send_(to_json(m)))
    return;
  if (flush) {
    this->pre_streaming_ = true;
    this->mic_seq_ = 0;
    this->framer_.reset();
    // sent from the ring by pump_pre, a piece each loop, not here: a wake must not hold the main loop
    this->pre_tail_ = (this->pre_head_ + kPreSamples - pre) % kPreSamples;
    this->pre_backlog_ = pre;
    this->pre_len_ = 0;
  }
  this->waking_until_ = now + kWakingS;
  this->update_hush_(now);
  this->update_ring_hold_(now);
  if (!this->chimed_ && score >= this->config_.min_wake_score) {
    this->chime_();
    this->chimed_ = true;
  }
  this->changed_();
}

void Satellite::chime_() {
  if (this->config_.wake_sound.empty() || this->config_.wake_sound == "off" || this->config_.wake_volume <= 0)
    return;
  auto pcm = this->assets_.decode("wake_" + this->config_.wake_sound);
  if (pcm.empty())
    return;
  this->mixer_.add_cue(std::move(pcm), volume_gain(this->config_.wake_volume));
}

void Satellite::doorbell_(double now) {
  this->doorbell_until_ = now + kDoorbellS;
  // a chime: the bell, twice (whatever the wake sound is set to)
  for (int i = 0; i < 2; i++) {
    auto pcm = this->assets_.decode("wake_bell");
    if (!pcm.empty())
      this->mixer_.add_cue(std::move(pcm), 0.6f, i == 0 ? 0 : kSampleRate / 3);
  }
  this->io_.log(1, "doorbell");
  this->changed_();
}

std::string Satellite::urgent_alert(double now) const {
  const double n = now + this->clock_offset_;
  std::string best;
  uint32_t seq = 0;
  for (const auto &kv : this->notices_) {
    const Notice &x = kv.second;
    if (x.severity != "urgent" || (x.expires_at > 0 && x.expires_at <= n))
      continue;
    if (best.empty() || x.seq > seq) {
      best = kv.first;
      seq = x.seq;
    }
  }
  return best;
}

void Satellite::action_press(double now) {
  const std::string alert = this->ringing(now) ? std::string() : this->urgent_alert(now);
  if (this->ringing(now)) {
    this->stop_alert_(now);
  } else if (!alert.empty() && !this->turn_) {
    // the button takes an urgent alert down, everywhere it shows (as "OK" would)
    JsonDocument m;
    m["t"] = "notice.ack";
    m["id"] = alert;
    if (this->send_(to_json(m))) {
      this->notices_.erase(alert);
      this->io_.log(1, "alert acknowledged (button)");
      this->changed_();
    }
  } else if (this->turn_) {
    this->cancel_turn_(now, "button");
  } else if (!this->mute_) {
    this->wake("push_to_talk", now);
  }
}

void Satellite::snooze(double now) {
  const auto ids = this->ringing_ids(now);
  if (ids.empty() && !this->mixer_.ringing(now))
    return;
  this->silenced_.insert(ids.begin(), ids.end());
  this->mixer_.stop_ring();
  this->io_.log(1, "snoozed (button)");
  if (!this->send_("{\"t\":\"timer.snooze\"}"))
    this->pending_snooze_ = true;
  this->persist_();
  this->changed_();
}

void Satellite::stop_alert_(double now) {
  const auto ids = this->ringing_ids(now);
  this->silenced_.insert(ids.begin(), ids.end());
  this->persist_();
  this->mixer_.stop_ring();
  this->io_.log(1, "ring stopped (button or stop word)");
  JsonDocument m;
  m["t"] = "timer.stop";
  JsonArray a = m["ids"].to<JsonArray>();
  for (const auto &id : ids)
    a.add(id);
  this->send_(to_json(m));
  this->changed_();
}

void Satellite::set_mute(bool muted, double now) {
  if (muted == this->mute_)
    return;
  this->mute_ = muted;
  JsonDocument m;
  m["t"] = "mute";
  m["state"] = muted;
  this->send_(to_json(m));
  if (muted) {
    this->waking_until_ = 0.0;
    this->stop_pre_();
    this->update_hush_(now);
    this->update_ring_hold_(now);
  }
  this->update_mic_();
  this->changed_();
}

// ------------------------------------------------------------------------------------------------------- the clock
// ------------------------------------------------------------------------------------------------------ music
const char *media_state_name(MediaState s) {
  switch (s) {
    case MediaState::PLAYING:
      return "playing";
    case MediaState::PAUSED:
      return "paused";
    case MediaState::BUFFERING:
      return "buffering";
    case MediaState::ERROR:
      return "error";
    default:
      return "stopped";
  }
}

void Satellite::media_state(MediaState s, double now, const std::string &error) {
  if (!this->media_caps_.enabled())
    return;
  if (s == MediaState::STOPPED && error.empty()) {
    if (this->board_idle_since_ < 0)
      this->board_idle_since_ = now;
  } else {
    this->board_idle_since_ = -1.0;
    if (s != MediaState::PLAYING)
      this->media_retry_ = false;  // paused or an error: the player took it
  }
  // the board's player says IDLE while a new stream opens: still buffering until it plays or fails. On a skip it
  // can say PLAYING (the old stream) and then IDLE (the old one closing) just after the media.play: not a stop.
  if (s == MediaState::STOPPED && error.empty() &&
      (this->media_ == MediaState::BUFFERING || now - this->media_since_ < kMediaSwitchS))
    return;
  if (s != this->media_)
    this->changed_();  // the music input's level follows (media_duck_db)
  const bool was = this->media_ == MediaState::PLAYING;
  this->media_ = s;
  this->report_media_(error);
  if (was != (s == MediaState::PLAYING))  // 1.13: the health 5 s into music and after it, like a sleep sound's
    this->diag_soon_(s == MediaState::PLAYING ? "music_started" : "music_stopped", now);
}

void Satellite::report_media_(const std::string &error) {
  if (!this->connected_ || !this->media_caps_.enabled())
    return;
  JsonDocument m;
  m["t"] = "media.state";
  m["state"] = media_state_name(this->media_);
  m["volume"] = this->media_volume_;
  if (this->media_ == MediaState::ERROR && !error.empty())
    m["error"] = error.substr(0, 80);
  std::string j = to_json(m);
  if (j == this->last_media_report_)
    return;
  if (this->send_(j))
    this->last_media_report_ = std::move(j);
}

void Satellite::tick(double now) {
  this->sync_wall_(now);
  if (this->media_retry_ && now - this->media_since_ >= kMediaRetryWindowS)
    this->media_retry_ = false;
  if (this->media_retry_ && this->board_idle_since_ >= 0 && now - this->board_idle_since_ >= kMediaRetryS &&
      (this->media_ == MediaState::BUFFERING || this->media_ == MediaState::PLAYING)) {
    // the player dropped the URL (it stays idle): give it once more, with a fresh start timeout
    this->media_retry_ = false;
    this->board_idle_since_ = -1.0;
    this->io_.log(1, "media: the player didn't take the stream; asking again");
    this->media_ = MediaState::BUFFERING;
    this->media_since_ = now;
    this->changed_();  // the YAML follows every change of the music's state (its level, the stop word's cutoff)
    this->io_.media_play(this->media_url_);
    if (this->media_ == MediaState::BUFFERING)
      this->report_media_();
  }
  if (this->media_ == MediaState::BUFFERING && now - this->media_since_ > kMediaStartS) {
    this->io_.media_stop();
    this->media_ = MediaState::ERROR;
    this->changed_();
    this->report_media_("the stream didn't start");
  }
  const double n = now + this->clock_offset_;
  for (const auto &id : this->timer_order_) {
    if (!this->clock_known_)
      break;  // kept timers wait for the clock (restore)
    const TimerInfo &t = this->timers_[id];
    if (this->rung_.count(id) || this->silenced_.count(id))
      continue;
    const double cap = t.is_alarm() ? MixerConst::kAlarmRingMaxS : MixerConst::kRingMaxS;
    if ((t.ringing || t.ends_at <= n) && n - t.ends_at < cap) {
      this->rung_.insert(id);
      this->io_.log(1, std::string(t.is_alarm() ? "alarm " : "timer ") + t.name + " rang");
      this->mixer_.ring(std::max(5.0, cap - (n - t.ends_at)), t.is_alarm(), now);
      JsonDocument m;
      m["t"] = "timer.rang";
      m["id"] = id;
      this->send_(to_json(m));
      this->changed_();
    }
  }
  if (this->waking_until_ > 0.0 && now >= this->waking_until_) {
    this->waking_until_ = 0.0;
    this->chimed_ = false;
    if (!this->turn_)
      this->stop_pre_();  // no turn_start came: stop sending the wake's audio
    this->update_hush_(now);
    this->update_ring_hold_(now);
    this->changed_();
  }
  if (this->error_until_ > 0.0 && now >= this->error_until_) {
    this->error_until_ = 0.0;
    this->changed_();
  }
  if (this->connected_)
    this->report_sound_(false, now);
  if (this->connected_ && this->next_diag_at_ > 0.0 && now >= this->next_diag_at_)
    this->report_diag_(now);
  const bool ringing = this->ringing(now);
  if (ringing != this->was_ringing_) {  // a ring that ended by itself: the LEDs, ducking and the stop word follow
    this->was_ringing_ = ringing;
    this->changed_();
  }
}

// The timers ringing here: rung, not stopped, and not past their ring time (5 minutes, 10 for an alarm, as the
// server), so one nobody stopped while offline stops showing and ducking when its ring ends.
std::vector<std::string> Satellite::ringing_ids(double now) const {
  std::vector<std::string> out;
  if (!this->clock_known_)
    return out;
  const double n = now + this->clock_offset_;
  const bool sounding = this->mixer_.ringing(now);
  for (const auto &id : this->timer_order_) {
    if (!this->rung_.count(id) || this->silenced_.count(id))
      continue;
    auto it = this->timers_.find(id);
    if (it == this->timers_.end())
      continue;
    const double cap = it->second.is_alarm() ? MixerConst::kAlarmRingMaxS : MixerConst::kRingMaxS;
    if (n - it->second.ends_at < cap || sounding)
      out.push_back(id);
  }
  return out;
}

// -------------------------------------------------------------------------------------------------------- sounds
std::string Satellite::sound_report_json_(double /*now*/) {
  JsonDocument m;
  m["t"] = "sound.state";
  m["playing"] = this->mixer_.playing();
  const std::string sid = this->mixer_.sound_id();
  if (sid.empty())
    m["sound"] = nullptr;
  else
    m["sound"] = sid;
  m["volume"] = this->mixer_.volume();
  auto e = this->mixer_.ends_at();
  if (e)
    m["ends_at"] = std::round(*e + this->clock_offset_);
  else
    m["ends_at"] = nullptr;
  return to_json(m);
}

void Satellite::report_sound_(bool force, double now) {
  const std::string j = this->sound_report_json_(now);
  if (force || j != this->last_sound_report_) {
    if (this->send_(j))
      this->last_sound_report_ = j;
  }
  const bool playing = this->mixer_.playing();
  if (playing != this->last_playing_) {
    this->last_playing_ = playing;
    this->diag_soon_(playing ? "sound_started" : "sound_stopped", now);
  }
}

// ---------------------------------------------------------------------------------------------------- health
// A `diag` (1.10) kDiagAfterS from now, unless one is due sooner; `why` says what it follows.
void Satellite::diag_soon_(const char *why, double now) {
  if (!this->connected_ || this->next_diag_at_ <= 0.0)
    return;
  if (now + kDiagAfterS < this->next_diag_at_) {
    this->next_diag_at_ = now + kDiagAfterS;
    this->diag_why_ = why;
  }
}

void Satellite::report_diag_(double now) {
  this->next_diag_at_ = now + kDiagS;
  const std::string why = this->diag_why_;
  this->diag_why_ = "periodic";
  DeviceDiag d;
  if (!this->io_.diag(d))
    return;
  JsonDocument m;
  m["t"] = "diag";
  m["why"] = why;
  JsonObject diag = m["diag"].to<JsonObject>();
  put_diag(diag, d, this->links_);
  put_low(diag, this->heap_low_, this->heap_low_during_, this->heap_low_at_);
  this->send_(to_json(m));
}

// Downloaded sounds stay in PSRAM up to kHeldBudget: before another download, let go of the least recently played
// ones (never the one playing) and tell the server, which fetches them again when wanted.
void Satellite::make_room_(const std::string &incoming, size_t size) {
  size_t total = size;
  for (const auto &kv : this->held_)
    if (kv.first != incoming)
      total += kv.second.len;
  const std::string playing = this->mixer_.playing() ? this->mixer_.sound_id() : std::string();
  JsonDocument m;
  m["t"] = "sound.dropped";
  JsonArray ids = m["ids"].to<JsonArray>();
  while (total > kHeldBudget) {
    auto victim = this->held_.end();
    for (auto it = this->held_.begin(); it != this->held_.end(); ++it) {
      if (it->first == playing || it->first == incoming)
        continue;
      if (victim == this->held_.end() || it->second.used < victim->second.used)
        victim = it;
    }
    if (victim == this->held_.end())
      break;
    total -= victim->second.len;
    ids.add(victim->first);
    this->held_.erase(victim);
  }
  if (ids.size() > 0)
    this->send_(to_json(m));
}

void Satellite::play_sound_(const std::string &id, std::optional<int> volume, std::optional<double> minutes,
                            double now) {
  auto h = this->held_.find(id);
  if (h != this->held_.end()) {
    this->pending_play_.reset();
    h->second.used = now;
    auto loop = std::make_shared<NsndLoop>(h->second.blob, h->second.len, h->second.header);
    this->mixer_.play(id, loop, volume, minutes, now);
    this->report_sound_(true, now);
    return;
  }
  if (recipe_for(id)) {
    auto g = this->generated_.find(id);
    if (g != this->generated_.end()) {
      this->pending_play_.reset();
      this->mixer_.play(id, std::make_shared<PcmLoop>(g->second.first, g->second.second), volume, minutes, now);
      this->report_sound_(true, now);
    } else {
      this->pending_play_ = PendingPlay{id, volume, minutes};
      this->io_.generate_sound(id);
    }
    return;
  }
  this->io_.log(2, "can't play " + id + ": not held");
  this->report_sound_(true, now);
}

void Satellite::sound_fetched(const std::string &id, std::shared_ptr<uint8_t> blob, size_t len, double now,
                              const std::string &sha256, bool checked) {
  bool ok = false;
  if (blob && valid_sound_id(id)) {
    auto h = parse_nsnd(blob.get(), len, !checked);
    if (h) {
      Held held;
      held.blob = blob;
      held.len = len;
      held.header = *h;
      held.hash = (sha256.size() == 64 ? sha256 : sha256_hex(blob.get(), len)).substr(0, 16);
      held.used = now;
      this->held_[id] = held;
      ok = true;
    } else {
      this->io_.log(2, "fetched " + id + " isn't a sound file");
    }
  }
  JsonDocument m;
  m["t"] = "sound.fetched";
  m["id"] = id;
  m["ok"] = ok;
  this->send_(to_json(m));
  this->diag_soon_("sound_fetched", now);  // a download is the likeliest internal RAM low point (#166)
  if (ok && this->pending_play_ && this->pending_play_->id == id) {
    PendingPlay p = *this->pending_play_;
    this->play_sound_(p.id, p.volume, p.minutes, now);
  } else if (!ok && this->pending_play_ && this->pending_play_->id == id) {
    this->pending_play_.reset();
  }
}

void Satellite::sound_generated(const std::string &id, std::shared_ptr<int16_t> pcm, size_t n, double now) {
  if (!pcm || n == 0) {
    this->io_.log(2, "couldn't make " + id);
    if (this->pending_play_ && this->pending_play_->id == id)
      this->pending_play_.reset();
    this->report_sound_(true, now);
    return;
  }
  // Keep one generated loop: 20 s at 16 kHz is 640 kB of PSRAM.
  this->generated_.clear();
  this->generated_[id] = {pcm, n};
  if (this->pending_play_ && this->pending_play_->id == id) {
    PendingPlay p = *this->pending_play_;
    this->play_sound_(p.id, p.volume, p.minutes, now);
  }
}

// ---------------------------------------------------------------------------------------------------- the pairing
void Satellite::say_code(std::string_view code) {
  size_t i = 0;
  for (const auto &clip : code_clips(code)) {
    auto pcm = this->assets_.decode(clip);
    // the phrase, a pause, then the digits a quarter second apart
    const size_t gap = i == 0 ? 0 : (i == 1 ? kSampleRate * 4 / 10 : kSampleRate / 4);
    i++;
    if (!pcm.empty())
      this->mixer_.add_cue(std::move(pcm), 0.8f, gap);
  }
}

// ------------------------------------------------------------------------------------------------------ for the LEDs
LedState Satellite::led_state(double now) const {
  if (this->pairing_)
    return LedState::PAIRING;
  if (this->ringing(now))
    return LedState::RINGING;
  if (this->offline_)
    return LedState::OFFLINE;
  if (this->error_until_ > now)
    return LedState::ERROR;
  if (this->turn_) {
    switch (this->phase_) {
      case Phase::THINKING:
        return LedState::THINKING;
      case Phase::SPEAKING:
        return LedState::SPEAKING;
      default:
        return LedState::LISTENING;
    }
  }
  if (this->waking_until_ > now)
    return LedState::WAKING;
  if (this->doorbell_until_ > now)
    return LedState::DOORBELL;
  if (!this->urgent_alert(now).empty())
    return LedState::ALERT;
  if (this->mute_)
    return LedState::MUTED;
  return LedState::IDLE;
}

bool Satellite::wants_stop_word(double now) const {
  // thinking too: a "stop" said before the reply starts cancels the turn as one during it does (wake() takes both).
  // On Dec 26 2026 a bare "stop" 0.3 s before the reply's first audio went unheard: the model was off.
  return this->ringing(now) || (this->turn_ && (this->phase_ == Phase::SPEAKING || this->phase_ == Phase::THINKING));
}

bool Satellite::wants_duck(double now) const {
  return this->turn_.has_value() || this->ringing(now) || this->mixer_.speech_pending_s() > 0.0 ||
         this->mixer_.cue_playing();
}

int Satellite::media_duck_db(double now) const {
  // the music's volume only while Homespeak's music is on: other music on the player (Home Assistant's) keeps 0 dB
  const bool ours = this->media_ != MediaState::STOPPED && this->media_ != MediaState::ERROR;
  const int level = !ours ? 0 : this->media_volume_ <= 0 ? kMediaSilentDb : (10 - this->media_volume_) * kMediaStepDb;
  return std::min(255, level + (this->wants_duck(now) ? kMediaDuckDb : 0));
}

bool Satellite::timer_active(double now) const {
  if (!this->clock_known_)
    return false;
  const double n = now + this->clock_offset_;
  for (const auto &kv : this->timers_)
    if (!kv.second.ringing && kv.second.ends_at > n)
      return true;
  return false;
}

LedTimer Satellite::first_timer(double now) const {
  const double n = now + this->clock_offset_;
  LedTimer out;
  if (!this->clock_known_)
    return out;
  double best = 0.0;
  bool found = false;
  for (const auto &kv : this->timers_) {
    const TimerInfo &t = kv.second;
    if (t.ringing || t.ends_at <= n)
      continue;
    if (!found || t.ends_at < best) {
      found = true;
      best = t.ends_at;
      out.seconds_left = static_cast<uint32_t>(t.ends_at - n);
      out.total_seconds = static_cast<uint32_t>(t.duration_s > 0 ? t.duration_s : t.ends_at - n);
    }
  }
  return out;
}

}  // namespace hs_core
