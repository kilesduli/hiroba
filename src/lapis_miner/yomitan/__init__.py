"""Yomitan dictionary engine, Japanese deinflection, compound decomposition, and furigana utilities."""

from lapis_miner.yomitan.database import DictionaryDatabase
from lapis_miner.yomitan.deinflector import DeinflectionCandidate, deinflect
from lapis_miner.yomitan.furigana import (
    build_furigana,
    format_frequency_fields,
    format_glossary_html,
    format_pitch_fields,
    furigana_to_reading,
    has_kanji,
    hiragana_to_katakana,
    is_kana,
    katakana_to_hiragana,
)
from lapis_miner.yomitan.lookup import YomitanLookupEngine
from lapis_miner.yomitan.structured_content import (
    render_glossary,
    render_glossary_item,
    render_structured_content_html,
    render_structured_content_text,
)

__all__ = [
    "DictionaryDatabase",
    "YomitanLookupEngine",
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
    "format_frequency_fields",
    "render_glossary",
    "render_glossary_item",
    "render_structured_content_html",
    "render_structured_content_text",
]
