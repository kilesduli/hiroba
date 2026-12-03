"""Shared data models and API contracts for Hiroba."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

_BLOCK_HTML_TAG_RE = re.compile(
    r"<\s*/?\s*(?:div|p|ul|ol|li|table|thead|tbody|tfoot|tr|td|th|blockquote|pre|hr|h[1-6]|details|summary)\b",
    re.IGNORECASE,
)
_BR_BEFORE_NL_RE = re.compile(r"(<br\s*/?>)[ \t]*\n", re.IGNORECASE)
_NL_BEFORE_BR_RE = re.compile(r"\n[ \t]*(<br\s*/?>)", re.IGNORECASE)
_BOLD_TAG_RE = re.compile(r"</?b>", re.IGNORECASE)


def strip_bold_tags(text: str) -> str:
    """Remove ``<b>`` and ``</b>`` tags from a sentence string."""
    if not text:
        return ""
    return _BOLD_TAG_RE.sub("", text)


def apply_bold_span(sentence: str, start: int, end: int) -> str:
    """Strip any existing ``<b>`` tags and bold the exact ``[start:end]`` slice."""
    plain = strip_bold_tags(sentence)
    if not plain or start < 0 or end <= start or end > len(plain):
        return plain
    return f"{plain[:start]}<b>{plain[start:end]}</b>{plain[end:]}"


def text_to_anki_html(text: str) -> str:
    """Convert plain-text newlines into ``<br>`` for Anki WebView rendering.

    Structured block HTML (such as Yomitan/MDX glossary HTML) is left untouched,
    while inline HTML tags (such as ``<b>target</b>`` in sentences) are preserved.
    """
    if not text or ("\n" not in text and "\r" not in text):
        return text
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if _BLOCK_HTML_TAG_RE.search(normalized):
        return normalized
    normalized = _BR_BEFORE_NL_RE.sub(r"\1", normalized)
    normalized = _NL_BEFORE_BR_RE.sub(r"\1", normalized)
    return normalized.replace("\n", "<br>")


class CardType(str, Enum):
    """Lapis note type card variants."""

    VOCAB = "vocab"
    WORD_AND_SENTENCE = "word_and_sentence"
    SENTENCE = "sentence"
    CLICK = "click"
    AUDIO = "audio"


@dataclass(frozen=True)
class NoteModelSchema:
    """Declarative field mapping for a supported Anki note model."""

    key: str  # "lapis" | "hiroba_english" | "basic"
    expression_field: str
    reading_field: str
    audio_field: str
    sentence_field: str
    sentence_translation_field: str
    main_definition_field: str
    sentence_audio_field: str = ""
    picture_field: str = ""
    pitch_position_field: str = ""
    pitch_categories_field: str = ""
    furigana_field: str = ""
    sentence_furigana_field: str = ""
    part_of_speech_field: str = ""
    glossary_field: str = ""
    hint_field: str = ""
    misc_info_field: str = ""
    is_sentence_card_field: str = ""


LAPIS_SCHEMA = NoteModelSchema(
    key="lapis",
    expression_field="Expression",
    reading_field="ExpressionReading",
    audio_field="ExpressionAudio",
    sentence_field="Sentence",
    sentence_translation_field="MainDefinition",
    main_definition_field="MainDefinition",
    sentence_audio_field="SentenceAudio",
    picture_field="Picture",
    pitch_position_field="PitchPosition",
    pitch_categories_field="PitchCategories",
    furigana_field="ExpressionFurigana",
    sentence_furigana_field="SentenceFurigana",
    glossary_field="Glossary",
    hint_field="Hint",
    misc_info_field="MiscInfo",
    is_sentence_card_field="IsSentenceCard",
)

HIROBA_ENGLISH_SCHEMA = NoteModelSchema(
    key="hiroba_english",
    expression_field="Word",
    reading_field="Phonetic",
    audio_field="WordAudio",
    sentence_field="Sentence",
    sentence_translation_field="SentenceTranslation",
    main_definition_field="MainDefinition",
    sentence_audio_field="SentenceAudio",
    picture_field="Picture",
    part_of_speech_field="PartOfSpeech",
    glossary_field="Glossary",
    hint_field="Hint",
    misc_info_field="MiscInfo",
    is_sentence_card_field="IsSentenceCard",
)

BASIC_SCHEMA = NoteModelSchema(
    key="basic",
    expression_field="Front",
    reading_field="",
    audio_field="",
    sentence_field="Front",
    sentence_translation_field="Back",
    main_definition_field="Back",
)


def resolve_note_schema(language: str, model_name: str) -> NoteModelSchema:
    """Resolve the active ``NoteModelSchema`` from card language and Anki model name."""
    norm = (model_name or "").strip().lower()
    lang = (language or "").strip().lower()
    if lang == "en":
        if norm == "basic":
            return BASIC_SCHEMA
        if norm != "lapis":
            return HIROBA_ENGLISH_SCHEMA
        return LAPIS_SCHEMA
    if not lang:
        if norm == "basic":
            return BASIC_SCHEMA
        if "english" in norm and norm != "lapis":
            return HIROBA_ENGLISH_SCHEMA
    return LAPIS_SCHEMA


@dataclass
class LapisNoteDraft:
    """Draft note matching the exact Lapis Anki note model fields."""

    deck_name: str = "japanese"
    model_name: str = "Lapis"
    expression: str = ""
    expression_furigana: str = ""
    expression_reading: str = ""
    expression_audio: str = ""
    selection_text: str = ""
    main_definition: str = ""
    definition_picture: str = ""
    sentence: str = ""
    sentence_furigana: str = ""
    sentence_audio: str = ""
    picture: str = ""
    glossary: str = ""
    hint: str = ""
    card_type: CardType = CardType.VOCAB
    pitch_position: str = ""
    pitch_categories: str = ""
    frequency: str = ""
    freq_sort: str = ""
    misc_info: str = ""
    tags: list[str] = field(default_factory=lambda: ["hiroba"])

    # Language mode & English-specific fields ("ja" | "en")
    language: str = "ja"
    part_of_speech: str = ""
    sentence_translation: str = ""

    # Optional local media attachments to upload via AnkiConnect storeMediaFile
    expression_audio_path: str | None = None
    sentence_audio_path: str | None = None
    picture_path: str | None = None

    def to_anki_fields(self) -> dict[str, str]:
        """Convert draft into target Anki model fields driven by ``NoteModelSchema``."""
        schema = resolve_note_schema(self.language, self.model_name)

        if schema.key == "hiroba_english":
            return {
                schema.expression_field: self.expression,
                schema.reading_field: self.expression_reading,
                schema.part_of_speech_field: self.part_of_speech,
                schema.audio_field: self.expression_audio,
                schema.main_definition_field: text_to_anki_html(self.main_definition),
                schema.glossary_field: text_to_anki_html(self.glossary),
                schema.sentence_field: text_to_anki_html(self.sentence),
                schema.sentence_translation_field: text_to_anki_html(self.sentence_translation),
                schema.sentence_audio_field: self.sentence_audio,
                schema.picture_field: self.picture,
                schema.hint_field: text_to_anki_html(self.hint),
                "IsWordAndSentenceCard": "x" if self.card_type == CardType.WORD_AND_SENTENCE else "",
                "IsClickCard": "x" if self.card_type == CardType.CLICK else "",
                schema.is_sentence_card_field: "x" if self.card_type == CardType.SENTENCE else "",
                "IsAudioCard": "x" if self.card_type == CardType.AUDIO else "",
                schema.misc_info_field: text_to_anki_html(self.misc_info),
            }

        if schema.key == "basic":
            front = self.sentence if self.card_type == CardType.SENTENCE and self.sentence else self.expression
            back_parts = [
                p
                for p in (
                    self.expression_reading,
                    self.part_of_speech,
                    self.main_definition,
                    self.sentence_translation,
                )
                if p
            ]
            return {
                schema.expression_field: text_to_anki_html(front),
                schema.main_definition_field: text_to_anki_html("\n".join(back_parts)),
            }

        # Lapis schema: sentence_translation maps to MainDefinition (matching
        # LAPIS_SCHEMA.sentence_translation_field and enrich_note_sentence_translation).
        lapis_main_def = self.main_definition
        if self.language == "en" and self.sentence_translation:
            if not lapis_main_def.strip():
                lapis_main_def = self.sentence_translation
            elif self.sentence_translation.strip() not in lapis_main_def:
                lapis_main_def = f"{lapis_main_def}\n{self.sentence_translation}"

        return {
            schema.expression_field: self.expression,
            schema.furigana_field: "" if self.language == "en" else self.expression_furigana,
            schema.reading_field: self.expression_reading,
            schema.audio_field: self.expression_audio,
            "SelectionText": text_to_anki_html(self.selection_text),
            schema.main_definition_field: text_to_anki_html(lapis_main_def),
            "DefinitionPicture": self.definition_picture,
            schema.sentence_field: text_to_anki_html(self.sentence),
            schema.sentence_furigana_field: (
                "" if self.language == "en" else text_to_anki_html(self.sentence_furigana)
            ),
            schema.sentence_audio_field: self.sentence_audio,
            schema.picture_field: self.picture,
            schema.glossary_field: text_to_anki_html(self.glossary),
            schema.hint_field: text_to_anki_html(self.hint),
            "IsWordAndSentenceCard": "x" if self.card_type == CardType.WORD_AND_SENTENCE else "",
            "IsClickCard": "x" if self.card_type == CardType.CLICK else "",
            schema.is_sentence_card_field: "x" if self.card_type == CardType.SENTENCE else "",
            "IsAudioCard": "x" if self.card_type == CardType.AUDIO else "",
            schema.pitch_position_field: "" if self.language == "en" else self.pitch_position,
            schema.pitch_categories_field: "" if self.language == "en" else self.pitch_categories,
            "Frequency": self.frequency,
            "FreqSort": self.freq_sort,
            schema.misc_info_field: text_to_anki_html(self.misc_info),
        }


@dataclass
class DictionaryInfo:
    """Metadata for an imported Yomitan or direct-read MDX dictionary."""

    id: int
    title: str
    revision: str
    format_version: int
    author: str = ""
    description: str = ""
    enabled: bool = True
    priority: int = 0
    term_count: int = 0
    meta_count: int = 0
    source_type: str = "yomitan"  # "yomitan" | "mdx"
    source_path: str = ""
    language: str = "all"  # "ja" | "en" | "all"


@dataclass
class PitchAccentEntry:
    """Pitch accent info from a Yomitan term_meta_bank."""

    dictionary: str
    reading: str
    position: int
    nasal: list[int] = field(default_factory=list)
    devoice: list[int] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


@dataclass
class FrequencyEntry:
    """Frequency info from a Yomitan term_meta_bank."""

    dictionary: str
    display_value: str
    value: int | None = None
    reading: str = ""


@dataclass
class TermEntry:
    """A single Yomitan term definition entry."""

    expression: str
    reading: str
    dictionary: str
    glossary_text: list[str] = field(default_factory=list)
    glossary_html: str = ""
    definition_tags: list[str] = field(default_factory=list)
    term_tags: list[str] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)
    score: int = 0
    sequence: int = 0
    matched_text: str = ""
    deinflection_reasons: list[str] = field(default_factory=list)


@dataclass
class CompoundComponent:
    """One segment of a decomposed compound word (e.g., 中国 + 人)."""

    text: str
    reading: str
    furigana: str
    summary: str = ""
    entries: list[TermEntry] = field(default_factory=list)


@dataclass
class SentenceToken:
    """Clickable token chip extracted from a Japanese sentence."""

    surface: str
    base_form: str
    reading: str
    pos: str
    start: int
    end: int
    is_content_word: bool = True
    is_punctuation: bool = False


@dataclass
class LookupResult:
    """Combined lookup result for a word, compound word, or sentence."""

    query: str
    exact_entries: list[TermEntry] = field(default_factory=list)
    components: list[CompoundComponent] = field(default_factory=list)
    suggested_reading: str = ""
    suggested_furigana: str = ""
    pitches: list[PitchAccentEntry] = field(default_factory=list)
    frequencies: list[FrequencyEntry] = field(default_factory=list)
    is_compound_fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the local HTTP bridge / browser extension."""
        return {
            "query": self.query,
            "suggested_reading": self.suggested_reading,
            "suggested_furigana": self.suggested_furigana,
            "is_compound_fallback": self.is_compound_fallback,
            "exact_entries": [
                {
                    "expression": e.expression,
                    "reading": e.reading,
                    "dictionary": e.dictionary,
                    "glossary_text": e.glossary_text,
                    "glossary_html": e.glossary_html,
                    "definition_tags": e.definition_tags,
                    "term_tags": e.term_tags,
                    "deinflection_reasons": e.deinflection_reasons,
                }
                for e in self.exact_entries[:15]
            ],
            "components": [
                {
                    "text": c.text,
                    "reading": c.reading,
                    "furigana": c.furigana,
                    "summary": c.summary,
                }
                for c in self.components
            ],
            "pitches": [
                {
                    "dictionary": p.dictionary,
                    "reading": p.reading,
                    "position": p.position,
                }
                for p in self.pitches[:10]
            ],
            "frequencies": [
                {
                    "dictionary": f.dictionary,
                    "display_value": f.display_value,
                    "value": f.value,
                }
                for f in self.frequencies[:10]
            ],
        }


@dataclass
class LLMAnalysisResult:
    """Structured output returned by LLM translation / dictionary assistant."""

    expression: str
    reading: str = ""
    furigana: str = ""
    main_definition: str = ""
    glossary_html: str = ""
    sentence_translation: str = ""
    sentence_furigana: str = ""
    pitch_hint: str = ""
    part_of_speech: str = ""
    language: str = "ja"
    notes: str = ""
    raw_response: str = ""


@dataclass
class OCRResult:
    """Result from screenshot OCR."""

    text: str
    image_path: str
    backend: str
    confidence: float | None = None
    error: str | None = None


@dataclass
class CapturePayload:
    """Payload received from browser extension via local HTTP bridge."""

    expression: str
    sentence: str = ""
    reading: str = ""
    definition: str = ""
    url: str = ""
    title: str = ""
    is_sentence: bool = False
    card_type: str = ""  # "" | "vocab" | "word_and_sentence" | "click" | "sentence" | "audio"
