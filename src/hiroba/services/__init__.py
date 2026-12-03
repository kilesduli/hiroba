"""Domain services for card building, Anki enrichment, and batch backfill."""

from hiroba.services.backfill import (
    backfill_hiroba_pitch_accents,
    backfill_hiroba_pitch_and_audio,
)
from hiroba.services.card_builder import (
    BASIC_SCHEMA,
    HIROBA_ENGLISH_SCHEMA,
    LAPIS_SCHEMA,
    NoteModelSchema,
    build_quick_add_draft,
    is_llm_configured,
    is_sentence_heuristic,
    resolve_note_schema,
)
from hiroba.services.enrichment import (
    attach_audio_to_anki_note,
    enrich_note_pitch,
    enrich_note_sentence_translation,
    is_word_audio_enabled,
    resolve_audio_field_name,
    resolve_word_audio_file,
    run_post_add_enrichments,
    should_auto_translate_sentence,
)

__all__ = [
    "BASIC_SCHEMA",
    "HIROBA_ENGLISH_SCHEMA",
    "LAPIS_SCHEMA",
    "NoteModelSchema",
    "attach_audio_to_anki_note",
    "backfill_hiroba_pitch_accents",
    "backfill_hiroba_pitch_and_audio",
    "build_quick_add_draft",
    "enrich_note_pitch",
    "enrich_note_sentence_translation",
    "is_llm_configured",
    "is_sentence_heuristic",
    "is_word_audio_enabled",
    "resolve_audio_field_name",
    "resolve_note_schema",
    "resolve_word_audio_file",
    "run_post_add_enrichments",
    "should_auto_translate_sentence",
]
