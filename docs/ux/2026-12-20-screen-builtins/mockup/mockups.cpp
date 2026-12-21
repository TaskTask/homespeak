// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
//
// Design mockups for Homespeak's built-in screens: timers, alarms, the doorbell and text alerts
// (TaskTask/homespeak docs/ux/2026-12-20-screen-builtins.md). Every size is an EU px through S()/X(), every colour
// and font a theme token, so the 4.3" (800x480) and the 7B (1024x600) builds draw them as the firmware would.
// Drawn on lv_layer_top(), over whatever page the render script put up. A mockup, not the firmware's code.
#include "mockups.h"

#include <vector>

#include <lvgl.h>

#include "core/screen.h"
#include "ui/theme.h"
#include "ui/ui_internal.h"

namespace {

std::vector<lv_obj_t*> g_objs;

namespace icon {
constexpr uint32_t kTimer = 0xF051B;        // timer-outline
constexpr uint32_t kAlarm = 0xF0020;        // alarm
constexpr uint32_t kSnooze = 0xF068E;       // alarm-snooze
constexpr uint32_t kChevronDown = 0xF0140;  // chevron-down
constexpr uint32_t kPlus = 0xF0415;         // plus
constexpr uint32_t kClose = 0xF0156;        // close
constexpr uint32_t kWind = 0xF059D;         // weather-windy
constexpr uint32_t kBellRing = 0xF009E;     // bell-ring
constexpr uint32_t kStop = 0xF04DB;         // stop
constexpr uint32_t kInfo = 0xF02FD;         // information-outline
}  // namespace icon

lv_obj_t* track(lv_obj_t* o) {
  g_objs.push_back(o);
  return o;
}

void clear() {
  for (lv_obj_t* o : g_objs) lv_obj_delete(o);
  g_objs.clear();
}

// A full-screen view on the top layer: the page under it keeps its state and comes back when it goes.
lv_obj_t* layer(lv_color_t bg) {
  lv_obj_t* l = track(ui_box(lv_layer_top(), 0, 0, kDisplayWidth, kDisplayHeight));
  lv_obj_set_style_bg_color(l, bg, 0);
  lv_obj_set_style_bg_opa(l, LV_OPA_COVER, 0);
  lv_obj_add_flag(l, LV_OBJ_FLAG_CLICKABLE);
  return l;
}

lv_obj_t* text(lv_obj_t* parent, const lv_font_t* f, lv_color_t c, const char* t) {
  return ui_label(parent, f, c, t);
}

// A button: an icon and/or a word, centred. Primary is the accent.
lv_obj_t* button(lv_obj_t* parent, int x, int y, int w, int h, uint32_t ic, const char* word, bool primary,
                 int font_eu = type::kBody) {
  lv_obj_t* b = ui::make_button(parent, x, y, w, h, nullptr, nullptr);
  if (primary) ui::set_button_primary(b);
  lv_obj_set_flex_flow(b, LV_FLEX_FLOW_ROW);
  lv_obj_set_flex_align(b, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
  lv_obj_set_style_pad_column(b, S(6), 0);
  const lv_color_t fg = primary ? theme_on_accent() : theme_text();
  if (ic != 0) ui_icon(b, S(font_eu + 4), ic, fg);
  if (word != nullptr) text(b, ui_font_medium(S(font_eu)), fg, word);
  return b;
}

// The minimise button (top left) and the clock (top right) every full-screen built-in has.
void chrome(lv_obj_t* l, bool minimise, const char* clock = "4:52 PM") {
  if (minimise) {
    lv_obj_t* b = ui::make_button(l, kSideMargin - S(8), S(8), S(52), S(44), nullptr, nullptr);
    lv_obj_center(ui_icon(b, S(28), icon::kChevronDown, theme_text()));
  }
  lv_obj_t* c = text(l, ui_font(S(type::kLabel)), theme_text_dim(), clock);
  lv_obj_align(c, LV_ALIGN_TOP_RIGHT, -kSideMargin, S(18));
}

lv_obj_t* arc(lv_obj_t* parent, int d, int pct, lv_color_t ind, lv_color_t trackc) {
  lv_obj_t* a = lv_arc_create(parent);
  lv_obj_set_size(a, d, d);
  lv_arc_set_rotation(a, 270);
  lv_arc_set_bg_angles(a, 0, 360);
  lv_arc_set_range(a, 0, 1000);
  lv_arc_set_value(a, pct * 10);
  lv_obj_remove_style(a, nullptr, LV_PART_KNOB);
  lv_obj_remove_flag(a, LV_OBJ_FLAG_CLICKABLE);
  lv_obj_set_style_arc_width(a, S(10), LV_PART_MAIN);
  lv_obj_set_style_arc_width(a, S(10), LV_PART_INDICATOR);
  lv_obj_set_style_arc_color(a, trackc, LV_PART_MAIN);
  lv_obj_set_style_arc_color(a, ind, LV_PART_INDICATOR);
  lv_obj_set_style_arc_rounded(a, true, LV_PART_INDICATOR);
  return a;
}

// ---- header chips: timers, alerts; over pages, held replies and the doorbell ----
struct Chip {
  uint32_t ic;
  lv_color_t ic_color;
  const char* name;
  const char* value;  // the time left, or nullptr
  bool ringing;
};

void chips(const std::vector<Chip>& list) {
  lv_obj_t* row = track(lv_obj_create(lv_layer_top()));
  lv_obj_remove_style_all(row);
  lv_obj_set_size(row, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
  lv_obj_set_style_pad_column(row, S(6), 0);
  lv_obj_align(row, LV_ALIGN_TOP_MID, 0, S(3));
  lv_obj_remove_flag(row, LV_OBJ_FLAG_SCROLLABLE);
  for (const Chip& c : list) {
    lv_obj_t* p = lv_obj_create(row);
    lv_obj_remove_style_all(p);
    lv_obj_set_size(p, LV_SIZE_CONTENT, S(28));
    lv_obj_set_style_radius(p, S(14), 0);
    lv_obj_set_style_bg_color(p, c.ringing ? theme_accent() : theme_surface(), 0);
    lv_obj_set_style_bg_opa(p, LV_OPA_COVER, 0);
    lv_obj_set_style_border_color(p, c.ringing ? theme_accent() : theme_line(), 0);
    lv_obj_set_style_border_width(p, 1, 0);
    lv_obj_set_style_pad_hor(p, S(10), 0);
    lv_obj_set_flex_flow(p, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(p, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(p, S(5), 0);
    const lv_color_t fg = c.ringing ? theme_on_accent() : theme_text();
    ui_icon(p, S(17), c.ic, c.ringing ? fg : c.ic_color);
    text(p, ui_font(S(15)), c.ringing ? fg : theme_text_dim(), c.name);
    if (c.value != nullptr) text(p, ui_font_medium(S(16)), fg, c.value);
  }
}

// ---- one timer, full screen ----
void timer_one() {
  lv_obj_t* l = layer(theme_bg());
  chrome(l, true);
  const int d = S(222);
  lv_obj_t* a = arc(l, d, 77, theme_accent(), theme_line());
  lv_obj_align(a, LV_ALIGN_TOP_MID, 0, S(16));
  lv_obj_t* name = text(l, ui_font(S(type::kLabel)), theme_text_dim(), "Pasta");
  lv_obj_align_to(name, a, LV_ALIGN_CENTER, 0, -S(50));
  lv_obj_t* t = text(l, ui_font_medium(S(type::kHero)), theme_text(), "7:42");
  lv_obj_align_to(t, a, LV_ALIGN_CENTER, 0, S(4));
  lv_obj_t* of = text(l, ui_font(S(type::kCaption)), theme_text_faint(), "of 10 min");
  lv_obj_align_to(of, a, LV_ALIGN_CENTER, 0, S(54));
  const int y = S(254), w = S(150), h = S(52);
  button(l, kDisplayWidth / 2 - w - S(8), y, w, h, icon::kPlus, "1 min", false);
  button(l, kDisplayWidth / 2 + S(8), y, w, h, icon::kClose, "Cancel", false);
}

// ---- several timers: cards in the order they were set, never re-sorted ----
struct Card {
  const char* name;
  const char* left;
  const char* of;
  int pct;
};

void timer_cards(const std::vector<Card>& cards) {
  lv_obj_t* l = layer(theme_bg());
  chrome(l, true);
  lv_obj_t* title = text(l, ui_font_medium(S(type::kTitle)), theme_text(), "Timers");
  lv_obj_set_pos(title, kSideMargin + S(56), S(18));
  const int n = static_cast<int>(cards.size());
  const int gap = S(12);
  const int w = (S(456) - gap * (n - 1)) / n;
  const int h = S(212);
  int x = X(12);
  for (const Card& c : cards) {
    lv_obj_t* k = ui_surface(l, x, S(68), w, h, S(radius::kTile));
    lv_obj_t* ic = ui_icon(k, S(20), icon::kTimer, theme_accent());
    lv_obj_set_pos(ic, S(12), S(12));
    lv_obj_t* nm = text(k, ui_font(S(type::kLabel)), theme_text_dim(), c.name);
    lv_obj_set_pos(nm, S(38), S(12));
    lv_obj_t* t = text(k, ui_font_medium(S(n >= 4 ? 36 : 46)), theme_text(), c.left);
    lv_obj_set_pos(t, S(12), S(44));
    lv_obj_t* bar = lv_bar_create(k);
    lv_obj_set_size(bar, w - S(24), S(6));
    lv_obj_set_pos(bar, S(12), S(n >= 4 ? 96 : 108));
    lv_bar_set_range(bar, 0, 100);
    lv_bar_set_value(bar, c.pct, LV_ANIM_OFF);
    lv_obj_set_style_bg_color(bar, theme_line(), LV_PART_MAIN);
    lv_obj_set_style_bg_color(bar, theme_accent(), LV_PART_INDICATOR);
    lv_obj_t* of = text(k, ui_font(S(type::kCaption)), theme_text_faint(), c.of);
    lv_obj_set_pos(of, S(12), S(n >= 4 ? 108 : 122));
    const int bw = (w - S(24) - S(8)) / 2;
    button(k, S(12), h - S(56), bw, S(44), icon::kPlus, "1", false, type::kLabel);
    button(k, S(12) + bw + S(8), h - S(56), bw, S(44), icon::kClose, nullptr, false, type::kLabel);
    x += w + gap;
  }
}

// ---- an alarm ringing, at night: black, the backlight at the night level ----
void alarm_ringing() {
  lv_obj_t* l = layer(lv_color_black());
  lv_obj_t* row = ui_box(l, 0, 0, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
  lv_obj_set_flex_align(row, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
  lv_obj_set_style_pad_column(row, S(8), 0);
  ui_icon(row, S(26), icon::kAlarm, theme_accent());
  text(row, ui_font_medium(S(type::kTitle)), theme_accent(), "Wake up");
  lv_obj_align(row, LV_ALIGN_TOP_MID, 0, S(22));
  lv_obj_t* t = text(l, ui_font(S(type::kDisplay)), theme_text(), "6:30");
  lv_obj_align(t, LV_ALIGN_TOP_MID, -S(18), S(56));
  lv_obj_t* ampm = text(l, ui_font_medium(S(type::kTitle)), theme_text_dim(), "AM");
  lv_obj_align_to(ampm, t, LV_ALIGN_OUT_RIGHT_BOTTOM, S(6), -S(18));
  lv_obj_t* sub = text(l, ui_font(S(type::kLabel)), theme_text_dim(), "Ringing on Bedroom left");
  lv_obj_align(sub, LV_ALIGN_TOP_MID, 0, S(184));
  const int y = S(234), h = S(64);
  button(l, X(12), y, S(272), h, icon::kSnooze, "Snooze 9 min", true, type::kTitle);
  button(l, X(12) + S(272) + S(12), y, S(172), h, 0, "Stop", false, type::kTitle);
}

// ---- a timer ringing, by day: the ring full, the ended timer at 0:00 (no count-up) ----
void timer_ringing() {
  lv_obj_t* l = layer(theme_bg());
  chrome(l, false);
  const int d = S(206);
  lv_obj_t* a = arc(l, d, 100, theme_accent(), theme_line());
  lv_obj_align(a, LV_ALIGN_TOP_MID, 0, S(16));
  lv_obj_t* name = text(l, ui_font_medium(S(type::kLabel)), theme_accent(), "Tea");
  lv_obj_align_to(name, a, LV_ALIGN_CENTER, 0, -S(46));
  lv_obj_t* t = text(l, ui_font_medium(S(64)), theme_text(), "0:00");
  lv_obj_align_to(t, a, LV_ALIGN_CENTER, 0, S(6));
  lv_obj_t* of = text(l, ui_font(S(type::kCaption)), theme_text_faint(), "4 min timer is done");
  lv_obj_align_to(of, a, LV_ALIGN_CENTER, 0, S(52));
  const int y = S(242), h = S(60);
  button(l, kDisplayWidth / 2 - S(200) - S(6), y, S(200), h, icon::kStop, "Stop", true, type::kTitle);
  button(l, kDisplayWidth / 2 + S(6), y, S(160), h, icon::kPlus, "1 min", false, type::kTitle);
}

// ---- a text alert, urgent ----
void alert_urgent() {
  lv_obj_t* l = layer(theme_bg());
  lv_obj_t* stripe = ui_box(l, 0, 0, S(8), kDisplayHeight);
  lv_obj_set_style_bg_color(stripe, theme_bad(), 0);
  lv_obj_set_style_bg_opa(stripe, LV_OPA_COVER, 0);
  chrome(l, false, "9:14 PM");
  lv_obj_t* chip = ui::icon_chip(l, S(56), icon::kWind, theme_bad(), true);
  lv_obj_set_pos(chip, X(8), S(20));
  lv_obj_t* over = text(l, ui_font_medium(S(type::kCaption)), theme_bad(), "URGENT  \xC2\xB7  WEATHER");
  lv_obj_set_pos(over, X(76), S(20));
  lv_obj_t* title = text(l, ui_font_medium(S(type::kHeadline)), theme_text(), "High Wind Warning");
  lv_obj_set_pos(title, X(76), S(40));
  lv_obj_t* meta = text(l, ui_font(S(type::kCaption)), theme_text_dim(),
                        "Until 4:00 AM  \xC2\xB7  National Weather Service, via Home Assistant");
  lv_obj_set_pos(meta, X(8), S(92));
  lv_obj_t* body = text(l, ui_font(S(type::kBody)), theme_text(),
                        "Southwest winds 35 to 45 mph with gusts to 65 mph. Trees and power lines may come "
                        "down; expect outages. Bring in or tie down anything loose outside.");
  lv_obj_set_width(body, S(456));
  lv_label_set_long_mode(body, LV_LABEL_LONG_MODE_WRAP);
  lv_obj_set_pos(body, X(8), S(122));
  button(l, kDisplayWidth - kSideMargin - S(160), S(258), S(160), S(52), 0xF0E1E, "Got it", true);
}

}  // namespace

void mock_scene(const std::string& name) {
  if (name == "clear") {
    clear();
  } else if (name == "timer1") {
    timer_one();
  } else if (name == "timers3") {
    timer_cards({{"Pasta", "7:42", "of 10 min", 77}, {"Bread", "41:10", "of 45 min", 91}, {"Tea", "2:05", "of 4 min", 52}});
  } else if (name == "timers4") {
    timer_cards({{"Pasta", "7:42", "of 10 min", 77},
                 {"Bread", "41:10", "of 45 min", 91},
                 {"Tea", "2:05", "of 4 min", 52},
                 {"Eggs", "9:30", "of 10 min", 95}});
  } else if (name == "chips-recipe") {
    chips({{icon::kTimer, theme_accent(), "Pasta", "7:42", false}, {icon::kTimer, theme_accent(), "Tea", "2:05", false}});
  } else if (name == "chips-doorbell") {
    chips({{icon::kTimer, theme_accent(), "Pasta", "7:42", false}, {icon::kBellRing, theme_accent(), "Tea", "done", true}});
  } else if (name == "chips-home") {
    chips({{icon::kWind, theme_warn(), "Wind Advisory", nullptr, false}, {icon::kTimer, theme_accent(), "Pasta", "7:42", false}});
  } else if (name == "alarm") {
    alarm_ringing();
  } else if (name == "timer-ringing") {
    timer_ringing();
  } else if (name == "alert") {
    alert_urgent();
  }
}
