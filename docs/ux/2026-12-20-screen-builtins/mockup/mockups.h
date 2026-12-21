// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
#include <string>

// Design mockups for Homespeak's built-in screens (timers, alarms, doorbell, alerts): drawn with the firmware's own
// theme and helpers on LVGL's top layer, over whatever page the render script put up. Not firmware code.
void mock_scene(const std::string& name);
