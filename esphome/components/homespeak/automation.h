// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// The YAML's actions: homespeak.wake, homespeak.action_press, homespeak.snooze, homespeak.say_pairing_code.
#include <string>

#include "esphome/core/automation.h"
#include "homespeak.h"

namespace esphome::homespeak {

template<typename... Ts> class WakeAction : public Action<Ts...>, public Parented<HomespeakComponent> {
 public:
  TEMPLATABLE_VALUE(std::string, word)
  void play(const Ts &...x) override { this->parent_->wake(this->word_.value(x...)); }
};

template<typename... Ts> class ActionPressAction : public Action<Ts...>, public Parented<HomespeakComponent> {
 public:
  void play(const Ts &...x) override { this->parent_->action_press(); }
};

template<typename... Ts> class SnoozeAction : public Action<Ts...>, public Parented<HomespeakComponent> {
 public:
  void play(const Ts &...x) override { this->parent_->snooze(); }
};

template<typename... Ts> class SayPairingCodeAction : public Action<Ts...>, public Parented<HomespeakComponent> {
 public:
  void play(const Ts &...x) override { this->parent_->say_pairing_code(); }
};

}  // namespace esphome::homespeak
