"""Post-add Anki note LLM enrichment (Japanese pitch accent & whole-sentence translation)."""

from __future__ import annotations

import logging
from typing import Any

from hiroba.formatting import safe_format_pitch_fields, safe_parse_pitch_hint
from hiroba.models import LapisNoteDraft, strip_bold_tags, text_to_anki_html
from hiroba.services.card_builder import resolve_note_schema

logger = logging.getLogger(__name__)


def enrich_note_pitch(
    *,
    note_id: int,
    draft: LapisNoteDraft,
    llm: Any,
    anki: Any,
) -> tuple[str, str]:
    """Query LLM for Japanese pitch accent and write ``PitchPosition`` / ``PitchCategories`` back."""
    expr = (draft.expression or "").strip()
    reading = (draft.expression_reading or "").strip()
    sentence = strip_bold_tags(draft.sentence or "").strip()
    hint, is_va = llm.analyze_pitch(expr, reading=reading, sentence=sentence)
    entries = safe_parse_pitch_hint(hint, reading=reading, source="AI", is_verb_or_adj=is_va)
    p_html, p_cat = safe_format_pitch_fields(entries, reading, is_verb_or_adj=is_va)
    if p_html:
        anki.update_note_fields(
            note_id,
            {"PitchPosition": p_html, "PitchCategories": p_cat},
            model_name=draft.model_name,
        )
    return p_html, p_cat


def enrich_note_sentence_translation(
    *,
    note_id: int,
    draft: LapisNoteDraft,
    llm: Any,
    anki: Any,
    target_lang: str = "简体中文",
) -> str:
    """Query LLM for whole-sentence translation and write it back to the appropriate model field."""
    plain_sentence = strip_bold_tags(draft.sentence or draft.expression or "").strip()
    if not plain_sentence:
        return ""
    try:
        translated = llm.translate_sentence(
            plain_sentence,
            language=draft.language,
            target_lang=target_lang,
        )
    except TypeError:
        translated = llm.translate_sentence(plain_sentence)
    translated = (translated or "").strip()
    if not translated:
        return ""

    schema = resolve_note_schema(draft.language, draft.model_name)
    html_tr = text_to_anki_html(translated)
    if schema.key == "basic":
        existing_back = draft.to_anki_fields().get("Back", "").strip()
        field_val = f"{existing_back}<br>{html_tr}" if existing_back else html_tr
        target_field = "Back"
    else:
        target_field = schema.sentence_translation_field
        field_val = html_tr

    anki.update_note_fields(
        note_id,
        {target_field: field_val},
        model_name=draft.model_name,
    )
    return translated
