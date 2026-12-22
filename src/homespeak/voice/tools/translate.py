# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""say_translation (#36, quick translations): "how do you say X in Spanish", "translate this to French".

The model translates (as it already can) and passes the phrase, the target language and the translation. The tool
checks them and hands back `speak_in`: the chain brain (brains/chain.py) then speaks the translated line itself, in
a multilingual ElevenLabs request with the language set (speech/elevenlabs.py), and adds both languages to the reply
text, which is what the paired screen shows. A brain that doesn't take `speak_in` (realtime) is told to say the
translation itself. Quick translations only: one or two sentences, no interpreter mode, no language detection.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from .base import Tool, ToolContext
from .phone import TRANSLATION, MAX_TITLE, Share, _cut, remember

MAX_TEXT = 300          # characters of the phrase and of its translation: a quick translation, not a document
MAX_ROMAN = 300
MAX_LANGUAGE = 40

# Language names (lower case) -> ISO 639-1 code (ISO 639-3 where there is none), the codes ElevenLabs' language_code
# takes. A name not listed still works: the line is spoken without the code and the model detects the language.
LANGUAGES: dict[str, str] = {
    "afrikaans": "af", "arabic": "ar", "armenian": "hy", "azerbaijani": "az", "belarusian": "be", "bengali": "bn",
    "bosnian": "bs", "bulgarian": "bg", "burmese": "my", "cantonese": "yue", "catalan": "ca", "chinese": "zh",
    "mandarin": "zh", "mandarin chinese": "zh", "croatian": "hr", "czech": "cs", "danish": "da", "dutch": "nl",
    "english": "en", "estonian": "et", "filipino": "fil", "tagalog": "fil", "finnish": "fi", "french": "fr",
    "galician": "gl", "georgian": "ka", "german": "de", "greek": "el", "gujarati": "gu", "hausa": "ha",
    "hebrew": "he", "hindi": "hi", "hungarian": "hu", "icelandic": "is", "indonesian": "id", "irish": "ga",
    "italian": "it", "japanese": "ja", "javanese": "jv", "kannada": "kn", "kazakh": "kk", "korean": "ko",
    "latvian": "lv", "lithuanian": "lt", "luxembourgish": "lb", "macedonian": "mk", "malay": "ms",
    "malayalam": "ml", "maltese": "mt", "maori": "mi", "māori": "mi", "marathi": "mr", "mongolian": "mn",
    "nepali": "ne", "norwegian": "no", "persian": "fa", "farsi": "fa", "polish": "pl", "portuguese": "pt",
    "brazilian portuguese": "pt", "punjabi": "pa", "romanian": "ro", "russian": "ru", "serbian": "sr",
    "slovak": "sk", "slovenian": "sl", "somali": "so", "spanish": "es", "swahili": "sw", "swedish": "sv",
    "tamil": "ta", "telugu": "te", "thai": "th", "turkish": "tr", "ukrainian": "uk", "urdu": "ur", "uzbek": "uz",
    "vietnamese": "vi", "welsh": "cy", "yoruba": "yo", "zulu": "zu",
}
_CODES = set(LANGUAGES.values())

# Said to a brain that speaks for itself (realtime); the chain brain replaces it with SPOKEN (brains/chain.py).
SAY_IT = ("Say the translation now, exactly as given, in {language}, with nothing before it but a few words at "
          "most. Don't spell it or explain it unless asked.")
SPOKEN = ("The translation was just said aloud in {language}, and both languages are in your reply on the screen. "
          "Don't say it again or read out the English: reply with nothing more, or at most one short English "
          "sentence if something about it really matters (formal or informal, a word that has no translation).")
TOO_LONG = ("That's longer than a quick translation: offer to translate a sentence or two at a time, and say "
            "nothing else.")
EMPTY = "Give the phrase, the language and the translation."


def _plain(s: Any, limit: int) -> str:
    """One line of plain text: no markdown, no surrounding quotes, whitespace collapsed. "" if too long (the caller
    says so) rather than cut, since a cut translation would be wrong."""
    if s is None:
        return ""
    t = re.sub(r"(\*\*|__|`)", "", str(s))
    t = re.sub(r"\s+", " ", t).strip()
    t = t.strip("\"'“”‘’«»「」").strip()
    return t if len(t) <= limit else "\x00"


def language_code(name: str) -> str:
    """The ISO code for a language name or code ("Spanish", "spanish (Mexico)", "es", "pt-BR"), "" if unknown."""
    n = unicodedata.normalize("NFC", name or "").strip().lower()
    if not n:
        return ""
    base = re.sub(r"\s*\(.*\)\s*$", "", n).strip()             # "spanish (mexico)"
    for cand in (n, base):
        if cand in LANGUAGES:
            return LANGUAGES[cand]
    code = re.split(r"[-_]", base)[0]                           # "pt-br", "zh_hans"
    if code in _CODES:
        return code
    words = base.split()                                        # "mexican spanish", "european portuguese"
    if words and words[-1] in LANGUAGES:
        return LANGUAGES[words[-1]]
    return ""


def language_label(name: str, code: str) -> str:
    """How the language is named in the reply: the model's name, capitalised ("Spanish"), or the code's name."""
    n = re.sub(r"\s+", " ", (name or "").strip())
    if n and n.lower() not in _CODES and len(n) <= MAX_LANGUAGE:
        return n[0].upper() + n[1:]
    for k, v in LANGUAGES.items():
        if v == code:
            return k.title()
    return n or "the other language"


def display_line(label: str, text: str, translation: str, romanization: str = "") -> str:
    """Both languages in one line, for the reply text and the screen: `Spanish: ¿Dónde está…? — “Where is…?”`.
    The screen font has only Latin letters (homespeak-hardware), so a translation in another script carries its
    romanization."""
    out = f"{label}: {translation}"
    if romanization and romanization.casefold() != translation.casefold():
        out += f" ({romanization})"
    if text and text.casefold() != translation.casefold():
        out += f" — “{text}”"
    return out


def normalize(args: dict[str, Any] | None) -> dict[str, Any] | str:
    """The checked call: {text, language, code, label, translation, romanization}, or the error to give."""
    if not isinstance(args, dict):
        return EMPTY
    text = _plain(args.get("text"), MAX_TEXT)
    translation = _plain(args.get("translation"), MAX_TEXT)
    romanization = _plain(args.get("romanization"), MAX_ROMAN)
    language = _plain(args.get("language"), MAX_LANGUAGE)
    if "\x00" in (text, translation):
        return TOO_LONG
    if not translation or not language or language == "\x00":
        return EMPTY
    if romanization == "\x00":
        romanization = ""
    code = language_code(language)
    return {"text": text, "language": language, "code": code, "label": language_label(language, code),
            "translation": translation, "romanization": romanization}


async def say_translation(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    t = normalize(args)
    if isinstance(t, str):
        return {"error": t}
    line = display_line(t["label"], t["text"], t["translation"], t["romanization"])
    # "send that to my phone" sends the line with both languages (tools/phone.py), not a note said after it
    title = f"{t['label']} for “{t['text']}”" if t["text"] else t["label"]
    remember(ctx.conversation, Share("answer", _cut(title, MAX_TITLE), line, what=TRANSLATION))
    return {"ok": True, "language": t["label"], "translation": t["translation"],
            "speak_in": {"text": t["translation"], "language": t["code"], "label": t["label"], "show": line},
            "say": SAY_IT.format(language=t["label"])}


def tools() -> list[Tool]:
    return [
        Tool(
            "say_translation",
            "Say a short phrase in another language: 'how do you say X in Spanish', 'translate this to French', "
            "'what's thank you in Japanese', 'what does gracias mean'. You translate; this speaks the translation "
            "in a voice that speaks that language and shows both languages on the screen. One or two sentences at "
            "most. Use it for every translation, even one word, and never write the translation in your own reply.",
            {"type": "object",
             "properties": {
                 "text": {"type": "string",
                          "description": "the phrase to translate, as it was given, e.g. 'Where is the train station?'"},
                 "language": {"type": "string",
                              "description": "the language to translate into, in English, e.g. 'Spanish', 'Japanese'"},
                 "translation": {"type": "string",
                                 "description": "the translation in that language's own script, e.g. "
                                                "'¿Dónde está la estación de tren?'"},
                 "romanization": {"type": "string",
                                  "description": "only for a language not written in Latin letters: how it's said "
                                                 "in Latin letters, e.g. 'Eki wa doko desu ka?'"}},
             "required": ["text", "language", "translation"]},
            say_translation),
    ]
