# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import pytest

from homespeak.voice.devices.wakewords import strip_wake


@pytest.mark.parametrize("heard,want", [
    ("Hey, Jarvis.", ""),
    ("Hey Jarvis, what time is it?", "What time is it?"),
    ("hey jarvis what's the weather", "What's the weather"),
    ("Jarvis, turn off the lights.", "Turn off the lights."),
    ("Hey Jarvis. Hey Jarvis, stop.", "Stop."),
    ("Okay Nabu, play ocean noise.", "Play ocean noise."),
    ("Vis, what time is it?", "What time is it?"),            # the wake word's tail through the margin
    ("arvis what's the weather", "What's the weather"),
    ("Visit the park.", "Visit the park."),                   # a word that only starts like it
    ("Nabu, stop.", "Stop."),
    ("What time is it?", "What time is it?"),          # nothing to strip: unchanged
    ("Tell Jarvis I said hi.", "Tell Jarvis I said hi."),   # only at the start
    ("Hey, what's up?", "Hey, what's up?"),
    ("", ""),
])
def test_strip_wake(heard, want):
    assert strip_wake(heard) == want


def test_strip_wake_only_the_devices_words():
    assert strip_wake("Okay Nabu, stop.", ["hey_jarvis", "push_to_talk"]) == "Okay Nabu, stop."
    assert strip_wake("Hey Jarvis, stop.", ["hey_jarvis", "push_to_talk"]) == "Stop."
    assert strip_wake("Hey Jarvis, stop.", ["unknown_word"]) == "Hey Jarvis, stop."
