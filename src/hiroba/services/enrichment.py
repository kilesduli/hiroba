"""Post-add Anki note enrichment (Japanese pitch accent, sentence translation, and word audio)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from hiroba.formatting import (
    extract_local_mdx_audio,
    safe_format_pitch_fields,
    safe_parse_pitch_hint,
)
from hiroba.models import (
    HIROBA_ENGLISH_SCHEMA,
    LAPIS_SCHEMA,
    LapisNoteDraft,
    resolve_note_schema,
    strip_bold_tags,
    text_to_anki_html,
)

logger = logging.getLogger(__name__)


def resolve_audio_field_name(
    anki: Any | None,
    *,
    model_name: str = "",
    language: str = "ja",
) -> str:
    """Determine the target Anki word-audio field name driven by ``NoteModelSchema``."""
    schema = resolve_note_schema(language, model_name)
    if anki is not None and model_name and hasattr(anki, "model_field_names"):
        try:
            fnames = anki.model_field_names(model_name)
            if fnames:
                candidates = (
                    schema.audio_field,
                    HIROBA_ENGLISH_SCHEMA.audio_field,
                    LAPIS_SCHEMA.audio_field,
                )
                for field_name in candidates:
                    if field_name and field_name in fnames:
                        return field_name
                return ""
        except Exception:
            pass
    return schema.audio_field


def resolve_word_audio_file(
    expr: str,
    *,
    reading: str = "",
    language: str = "ja",
    source: str = "auto",
    try_mdx: bool = True,
    db: Any | None = None,
    lookup_engine: Any | None = None,
    audio_service: Any | None = None,
    entries: list[Any] | None = None,
    preferred_accent: str = "",
) -> tuple[Path | None, str, str]:
    """Resolve a word pronunciation file (local MDD first, then online audio service).

    Returns ``(path, actual_source, effective_reading)``.
    """
    clean_expr = (expr or "").strip()
    eff_reading = (reading or "").strip()

    if try_mdx and clean_expr and db is not None:
        try:
            mdd_path = extract_local_mdx_audio(
                db,
                lookup_engine,
                clean_expr,
                entries=entries,
                preferred_accent=preferred_accent,
            )
            if mdd_path is not None and Path(mdd_path).is_file():
                return Path(mdd_path), "mdx", eff_reading
        except Exception as exc:  # noqa: BLE001
            logger.debug("[音频:MDD] 本地词典音频提取失败，回退在线音源: %s", exc)

    if audio_service is None:
        return None, "", eff_reading

    online_req = "auto" if source == "mdx" else (source or "auto")

    # JPod101 requires kana reading; resolve via local dictionary when omitted
    if language == "ja" and not eff_reading and clean_expr and lookup_engine is not None:
        try:
            lres = lookup_engine.lookup(clean_expr)
            if getattr(lres, "suggested_reading", ""):
                eff_reading = str(lres.suggested_reading).strip()
                logger.debug("[音频] 自动补全读音用于拉取音频: %r -> %r", clean_expr, eff_reading)
        except Exception:
            pass

    target = clean_expr or eff_reading
    if not target:
        return None, "", eff_reading

    if hasattr(audio_service, "fetch_audio_with_source"):
        try:
            p, actual = audio_service.fetch_audio_with_source(
                target,
                reading=eff_reading,
                source=online_req,
                lang=language,
            )
        except TypeError:
            try:
                p, actual = audio_service.fetch_audio_with_source(
                    target,
                    reading=eff_reading,
                    lang=language,
                )
            except TypeError:
                try:
                    p, actual = audio_service.fetch_audio_with_source(
                        target,
                        reading=eff_reading,
                        source=online_req,
                    )
                except TypeError:
                    p, actual = audio_service.fetch_audio_with_source(
                        target,
                        reading=eff_reading,
                    )
        return (Path(p) if p is not None else None), str(actual or ""), eff_reading

    if hasattr(audio_service, "fetch_audio"):
        try:
            p = audio_service.fetch_audio(target, reading=eff_reading, lang=language)
        except TypeError:
            p = audio_service.fetch_audio(target, reading=eff_reading)
        actual = str(getattr(audio_service, "last_fetched_source", None) or online_req)
        return (Path(p) if p is not None else None), actual, eff_reading

    return None, "", eff_reading


def attach_audio_to_anki_note(
    anki: Any | None,
    note_id: int,
    audio_path: Path | str,
    *,
    model_name: str = "",
    language: str = "ja",
) -> tuple[str, str] | None:
    """Upload ``audio_path`` to Anki media and patch the note's word-audio field."""
    if anki is None:
        return None
    if not hasattr(anki, "store_media_file_from_path") or not hasattr(anki, "update_note_fields"):
        return None
    p = Path(audio_path)
    if not p.is_file():
        return None
    audio_field = resolve_audio_field_name(anki, model_name=model_name, language=language)
    if not audio_field:
        return None
    stored = anki.store_media_file_from_path(p)
    anki.update_note_fields(
        note_id,
        {audio_field: f"[sound:{stored}]"},
        model_name=model_name or None,
    )
    return audio_field, stored


def enrich_note_pitch(
    *,
    note_id: int,
    draft: LapisNoteDraft,
    llm: Any,
    anki: Any,
) -> tuple[str, str]:
    """Query LLM for Japanese pitch accent and write pitch fields back via ``NoteModelSchema``."""
    schema = resolve_note_schema(draft.language, draft.model_name)
    expr = (draft.expression or "").strip()
    reading = (draft.expression_reading or "").strip()
    sentence = strip_bold_tags(draft.sentence or "").strip()
    hint, is_va = llm.analyze_pitch(expr, reading=reading, sentence=sentence)
    entries = safe_parse_pitch_hint(hint, reading=reading, source="AI", is_verb_or_adj=is_va)
    p_html, p_cat = safe_format_pitch_fields(entries, reading, is_verb_or_adj=is_va)
    if p_html and schema.pitch_position_field:
        updates = {schema.pitch_position_field: p_html}
        if schema.pitch_categories_field:
            updates[schema.pitch_categories_field] = p_cat
        anki.update_note_fields(
            note_id,
            updates,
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
    target_field = schema.sentence_translation_field
    if not target_field:
        return translated
    if target_field == schema.main_definition_field:
        existing = draft.to_anki_fields().get(target_field, "").strip()
        field_val = f"{existing}<br>{html_tr}" if existing and html_tr not in existing else html_tr
    else:
        field_val = html_tr

    anki.update_note_fields(
        note_id,
        {target_field: field_val},
        model_name=draft.model_name,
    )
    return translated
