# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Which spoken words acknowledge an alert that is up on the device's screen ("got it", "OK", "dismiss the
alert"). The whole utterance has to be one of them: "OK, what's the weather" still goes to the model."""
from __future__ import annotations

import re

ACK_WORDS = {"gotit", "ok", "okay", "kay", "dismiss", "clear", "close", "acknowledge", "acknowledged", "understood",
             "thanks", "thank"}
FILLER = {"the", "alert", "alerts", "warning", "warnings", "message", "notice", "that", "this", "it", "you", "please",
          "yes", "yeah", "all", "right", "alright", "i", "i'm", "im", "and", "so", "um", "uh", "oh", "hey", "very",
          "much", "fine", "good", "great", "cool", "thats", "that's"}


def is_ack_phrase(text: str) -> bool:
    w = re.sub(r"[^a-z' ]+", " ", text.lower().replace("o.k.", "ok").replace("got it", "gotit")).split()
    if not w or len(w) > 6 or re.search(r"\d", text):
        return False
    return any(x in ACK_WORDS for x in w) and all(x in ACK_WORDS or x in FILLER for x in w)
