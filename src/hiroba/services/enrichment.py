"""Post-add Anki note enrichment (Japanese pitch accent, sentence translation, and word audio)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from hiroba.config import AppConfig
from hiroba.formatting import (
    extract_local_mdx_audio,
    safe_format_pitch_fields,
    safe_parse_pitch_hint,
)
from hiroba.models import (
    HIROBA_ENGLISH_SCHEMA,
    LAPIS_SCHEMA,
    CardType,
    LapisNoteDraft,
    resolve_note_schema,
    strip_bold_tags,
    text_to_anki_html,
)
from hiroba.services.card_builder import is_llm_configured, is_sentence_heuristic

logger = logging.getLogger(__name__)


def is_word_audio_enabled(
    config: AppConfig,
    *,
    language: str = "ja",
    has_local_db: bool = False,
) -> bool:
    """Return True if word pronunciation audio fetching is enabled for ``language``.

    Explicit ``audio_source == "none"`` disables audio globally. Disabling all 3
    Japanese online sources (``audio_enabled_sources == []``) only disables Japanese
    online fetching—it does not block English audio or local MDX/MDD dictionary audio.
    """
    cfg_source = (getattr(config, "audio_source", "auto") or "auto").strip().lower()
    if cfg_source == "none":
        return False
    if (language or "ja").strip().lower() == "en":
        return True
    if cfg_source != "auto":
        return True
    if has_local_db:
        return True
    enabled_raw = getattr(config, "audio_enabled_sources", None)
    if enabled_raw is None:
        return True
    return bool(enabled_raw)


def should_auto_translate_sentence(draft: LapisNoteDraft, config: AppConfig) -> bool:
    """Return True if ``draft`` is an untranslated whole-sentence card eligible for LLM translation."""
    if not getattr(config, "llm_auto_translate_sentence_after_add", False):
        return False
    if draft.card_type != CardType.SENTENCE:
        return False

    raw_sent = (draft.sentence or "").strip()
    if not raw_sent or "<b>" in raw_sent.lower():
        return False
    plain_sent = strip_bold_tags(raw_sent).strip()
    expr_plain = strip_bold_tags(draft.expression or "").strip()
    if expr_plain and expr_plain != plain_sent:
        return False

    if draft.language == "en":
        if (draft.sentence_translation or "").strip() or (draft.main_definition or "").strip():
            return False
    elif (draft.main_definition or "").strip():
        return False
    return True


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


def run_post_add_enrichments(
    *,
    note_id: int,
    draft: LapisNoteDraft,
    config: AppConfig,
    anki: Any | None,
    llm: Any | None = None,
    audio_service: Any | None = None,
    db: Any | None = None,
    lookup_engine: Any | None = None,
    entries: list[Any] | None = None,
    submit_fn: Callable[[Callable[[], Any]], Any] | None = None,
    on_pitch: Callable[[str, str], None] | None = None,
    on_audio: Callable[[str, str, str], None] | None = None,
    on_translation: Callable[[str], None] | None = None,
    on_error: Callable[[str, Exception], None] | None = None,
) -> list[str]:
    """Orchestrate post-add pitch, word audio, and whole-sentence translation enrichments.

    Dispatches each eligible enrichment task through ``submit_fn`` when provided, or
    runs synchronously when ``submit_fn`` is ``None``. Returns the list of task kinds
    scheduled/executed (subset of ``["pitch", "audio", "sentence_translation"]``).
    """
    if anki is None or not hasattr(anki, "update_note_fields"):
        return []

    scheduled: list[str] = []
    expr = (draft.expression or "").strip()
    reading = (draft.expression_reading or "").strip()
    is_sent_card = draft.card_type == CardType.SENTENCE or (
        bool(expr)
        and is_sentence_heuristic(expr, language=draft.language, lookup_engine=lookup_engine)
    )
    llm_ready = llm is not None and is_llm_configured(config)

    def _dispatch(kind: str, work: Callable[[], None]) -> None:
        scheduled.append(kind)
        if submit_fn is not None:
            submit_fn(work)
        else:
            work()

    # 1. Japanese pitch accent enrichment
    if (
        getattr(config, "llm_auto_pitch_after_add", False)
        and draft.language == "ja"
        and not is_sent_card
        and expr
        and not (draft.pitch_position or "").strip()
        and llm_ready
        and hasattr(llm, "analyze_pitch")
    ):
        def _run_pitch() -> None:
            try:
                p_html, p_cat = enrich_note_pitch(
                    note_id=note_id,
                    draft=draft,
                    llm=llm,
                    anki=anki,
                )
                if p_html and on_pitch is not None:
                    on_pitch(p_html, p_cat)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[声调补充] 卡片 #%d (%s) 失败: %s", note_id, expr, exc)
                if on_error is not None:
                    on_error("pitch", exc)

        _dispatch("pitch", _run_pitch)

    # 2. Word audio enrichment (local MDD + online fallback)
    cfg_audio_src = (getattr(config, "audio_source", "auto") or "auto").strip().lower()
    if (
        not draft.expression_audio_path
        and not (draft.expression_audio or "").strip()
        and not is_sent_card
        and (expr or reading)
        and is_word_audio_enabled(config, language=draft.language, has_local_db=db is not None)
        and hasattr(anki, "store_media_file_from_path")
        and (audio_service is not None or db is not None)
    ):
        pref_accent = getattr(config, "english_accent", "us") if draft.language == "en" else ""
        entries_snapshot = list(entries) if entries else None

        def _run_audio() -> None:
            try:
                audio_path, actual_src, _eff_r = resolve_word_audio_file(
                    expr,
                    reading=reading,
                    language=draft.language,
                    source=cfg_audio_src,
                    try_mdx=True,
                    db=db,
                    lookup_engine=lookup_engine,
                    audio_service=audio_service,
                    entries=entries_snapshot,
                    preferred_accent=pref_accent,
                )
                if audio_path is not None:
                    attached = attach_audio_to_anki_note(
                        anki,
                        note_id,
                        audio_path,
                        model_name=draft.model_name,
                        language=draft.language,
                    )
                    if attached is not None and on_audio is not None:
                        audio_field, stored = attached
                        on_audio(audio_field, stored, actual_src)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[音频补充] 卡片 #%d (%s) 失败: %s", note_id, expr or reading, exc)
                if on_error is not None:
                    on_error("audio", exc)

        _dispatch("audio", _run_audio)

    # 3. Whole-sentence translation enrichment
    if (
        should_auto_translate_sentence(draft, config)
        and llm_ready
        and hasattr(llm, "translate_sentence")
    ):
        target_lang = (getattr(config, "llm_target_lang", "简体中文") or "简体中文").strip()

        def _run_translation() -> None:
            try:
                tr = enrich_note_sentence_translation(
                    note_id=note_id,
                    draft=draft,
                    llm=llm,
                    anki=anki,
                    target_lang=target_lang,
                )
                if tr and on_translation is not None:
                    on_translation(tr)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[整句翻译] 卡片 #%d 失败: %s", note_id, exc)
                if on_error is not None:
                    on_error("sentence_translation", exc)

        _dispatch("sentence_translation", _run_translation)

    return scheduled
