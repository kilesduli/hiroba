"""Single source of truth for Anki note model schemas, card drafting, and heuristics."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from hiroba.config import AppConfig
from hiroba.formatting import (
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    safe_format_pitch_fields,
    summarize_compound_result,
    summarize_entry_text,
)
from hiroba.models import CapturePayload, CardType, LapisNoteDraft
from hiroba.net import is_local_url

logger = logging.getLogger(__name__)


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
    pitch_position_field: str = ""
    pitch_categories_field: str = ""


LAPIS_SCHEMA = NoteModelSchema(
    key="lapis",
    expression_field="Expression",
    reading_field="ExpressionReading",
    audio_field="ExpressionAudio",
    sentence_field="Sentence",
    sentence_translation_field="MainDefinition",
    main_definition_field="MainDefinition",
    pitch_position_field="PitchPosition",
    pitch_categories_field="PitchCategories",
)

HIROBA_ENGLISH_SCHEMA = NoteModelSchema(
    key="hiroba_english",
    expression_field="Word",
    reading_field="Phonetic",
    audio_field="WordAudio",
    sentence_field="Sentence",
    sentence_translation_field="SentenceTranslation",
    main_definition_field="MainDefinition",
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
    if language == "en":
        if norm == "basic":
            return BASIC_SCHEMA
        if norm != "lapis":
            return HIROBA_ENGLISH_SCHEMA
    return LAPIS_SCHEMA


def is_llm_configured(config: AppConfig) -> bool:
    """Return True if an LLM API key is configured or base_url points to a local server."""
    if (config.llm_api_key or "").strip():
        return True
    return is_local_url(config.llm_base_url or "")


def is_sentence_heuristic(
    text: str,
    *,
    language: str | None = None,
    lookup_engine: Any | None = None,
) -> bool:
    """Determine whether ``text`` is a sentence rather than a single word/phrase."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if lookup_engine is not None and hasattr(lookup_engine, "is_sentence"):
        try:
            return bool(lookup_engine.is_sentence(cleaned))
        except Exception:
            pass
    if language == "en":
        return ("\n" in cleaned) or (
            len(cleaned.split()) >= 5 and any(ch in cleaned for ch in (".", "!", "?"))
        )
    return any(ch in cleaned for ch in ("。", "！", "？", "\n"))


def build_quick_add_draft(
    payload: CapturePayload,
    config: AppConfig,
    lookup_engine: Any | None = None,
    *,
    exact_entries_out: list[Any] | None = None,
) -> LapisNoteDraft:
    """Build a fully enriched ``LapisNoteDraft`` from a browser-extension capture payload."""
    from hiroba.language import detect_language, extract_english_pos_from_entries

    expr = (payload.expression or "").strip()
    reading = (payload.reading or "").strip()
    definition = (payload.definition or "").strip()
    sentence = (payload.sentence or "").strip()
    glossary = ""
    pitch_pos = ""
    pitch_cat = ""
    freq_html = ""
    freq_sort = ""
    part_of_speech = ""
    lang = (
        detect_language(expr or sentence)
        if config.auto_detect_language
        else "ja"
    )

    if lookup_engine is not None and expr:
        try:
            res = lookup_engine.lookup(expr)
            if exact_entries_out is not None and res.exact_entries:
                exact_entries_out.extend(res.exact_entries)
            if not reading and res.suggested_reading:
                reading = res.suggested_reading
            if not definition:
                if res.exact_entries:
                    definition = summarize_entry_text(
                        res.exact_entries[0],
                        sentence=sentence,
                        use_external_tagger=bool(config.use_english_pos_tagger),
                    )
                elif res.components:
                    definition = summarize_compound_result(res)
            if res.exact_entries:
                glossary = safe_format_glossary_html(res.exact_entries)
                if lang == "en":
                    part_of_speech = extract_english_pos_from_entries(
                        res.exact_entries,
                        word=expr,
                        sentence=sentence,
                        use_external_tagger=bool(config.use_english_pos_tagger),
                    )
            if lang == "ja":
                pitch_pos, pitch_cat = safe_format_pitch_fields(res.pitches, reading)
            freq_html, freq_sort = safe_format_frequency_fields(res.frequencies)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Quick-add lookup failed for %s: %s", expr, exc)

    furigana = "" if lang == "en" else safe_build_furigana(expr, reading)
    req_ct = (payload.card_type or "").strip().lower()
    try:
        if req_ct:
            card_type = CardType(req_ct)
        elif payload.is_sentence:
            card_type = CardType.SENTENCE
        else:
            card_type = CardType(config.default_card_type)
    except ValueError:
        card_type = CardType.VOCAB

    target_deck = (
        (config.english_deck or "english")
        if lang == "en"
        else (config.default_deck or "japanese")
    )
    target_model = (
        (config.english_model or "Hiroba English")
        if lang == "en"
        else (config.default_model or "Lapis")
    )
    misc_parts = [p for p in (payload.title.strip(), payload.url.strip()) if p]
    return LapisNoteDraft(
        deck_name=target_deck,
        model_name=target_model,
        expression=expr,
        expression_furigana=furigana,
        expression_reading=reading,
        main_definition=definition,
        sentence=sentence,
        glossary=glossary,
        card_type=card_type,
        pitch_position=pitch_pos,
        pitch_categories=pitch_cat,
        frequency=freq_html,
        freq_sort=freq_sort,
        misc_info=" · ".join(misc_parts),
        tags=list(config.default_tags or ["hiroba"]),
        language=lang,
        part_of_speech=part_of_speech,
    )
