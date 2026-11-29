"""Yomitan dictionary engine, Japanese deinflection, compound decomposition, and furigana utilities."""

from hiroba.yomitan.database import DictionaryDatabase
from hiroba.yomitan.deinflector import DeinflectionCandidate, deinflect
from hiroba.yomitan.furigana import (
    build_furigana,
    format_frequency_fields,
    format_glossary_html,
    format_pitch_fields,
    furigana_to_reading,
    has_kanji,
    hiragana_to_katakana,
    is_kana,
    katakana_to_hiragana,
    parse_pitch_hint,
)
from hiroba.yomitan.lookup import YomitanLookupEngine
from hiroba.yomitan.structured_content import (
    render_glossary,
    render_glossary_item,
    render_structured_content_html,
    render_structured_content_text,
)
from hiroba.yomitan.tokenizer import MorphToken, MorphTokenizer, detect_tokenizer_status

__all__ = [
    "DictionaryDatabase",
    "MorphToken",
    "MorphTokenizer",
    "YomitanLookupEngine",
    "detect_tokenizer_status",
    "DeinflectionCandidate",
    "deinflect",
    "build_furigana",
    "furigana_to_reading",
    "katakana_to_hiragana",
    "hiragana_to_katakana",
    "is_kana",
    "has_kanji",
    "format_glossary_html",
    "format_pitch_fields",
    "parse_pitch_hint",
    "format_frequency_fields",
    "render_glossary",
    "render_glossary_item",
    "render_structured_content_html",
    "render_structured_content_text",
]
