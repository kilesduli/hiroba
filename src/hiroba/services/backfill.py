"""Batch backfill service for missing pitch accents and word audio on Hiroba Anki cards."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Callable

from hiroba.formatting import (
    extract_local_mdx_audio,
    safe_format_pitch_fields,
    safe_parse_pitch_hint,
)
from hiroba.services.card_builder import is_sentence_heuristic

logger = logging.getLogger(__name__)


def backfill_hiroba_pitch_and_audio(
    *,
    anki: Any,
    llm: Any | None = None,
    audio_service: Any | None = None,
    db: Any | None = None,
    lookup_engine: Any | None = None,
    model_names: tuple[str, ...] | list[str] | None = None,
    model_name: str | None = None,
    tag: str = "hiroba",
    backfill_pitch: bool = True,
    backfill_audio: bool = True,
    on_progress: Callable[[int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Backfill missing PitchPosition/PitchCategories and/or word audio for Hiroba-mined cards."""
    from hiroba.language import detect_language
    from hiroba.models import strip_bold_tags
    from hiroba.yomitan.furigana import furigana_to_reading

    raw_models: list[str] = []
    if model_names:
        raw_models.extend(str(m).strip() for m in model_names if str(m).strip())
    elif model_name:
        raw_models.append(str(model_name).strip())
    else:
        raw_models.extend(["Lapis", "Hiroba English"])

    unique_models: list[str] = []
    for m in raw_models:
        if m and m not in unique_models:
            unique_models.append(m)

    note_ids: list[int] = []
    seen_ids: set[int] = set()
    for m in unique_models:
        safe_model = m.replace("\\", "\\\\").replace('"', '\\"')
        query = f'tag:{tag} note:"{safe_model}"'
        try:
            found = anki.find_notes(query)
        except Exception:
            found = []
        for nid in found or ():
            nid_int = int(nid)
            if nid_int not in seen_ids:
                seen_ids.add(nid_int)
                note_ids.append(nid_int)

    if not note_ids:
        return {
            "total": 0,
            "updated": 0,
            "pitch_updated": 0,
            "audio_updated": 0,
            "skipped": 0,
            "failed": 0,
            "editor_open_blocked": 0,
            "last_error": "",
        }

    infos = anki.notes_info(note_ids)

    candidates: list[tuple[int, str, str, str, str, str, str, bool, bool]] = []
    skipped = 0
    for info in infos:
        nid = int(info.get("noteId", 0))
        note_model = str(info.get("modelName") or (unique_models[0] if unique_models else "Lapis"))
        fields = info.get("fields") or {}

        def _fval(name: str) -> str:
            obj = fields.get(name)
            if isinstance(obj, dict):
                return str(obj.get("value") or "").strip()
            return str(obj or "").strip()

        if _fval("IsSentenceCard"):
            skipped += 1
            continue

        if "Word" in fields:
            expr_field = "Word"
        elif "Expression" in fields:
            expr_field = "Expression"
        else:
            skipped += 1
            continue

        expr = strip_bold_tags(_fval(expr_field)).strip()
        if not expr:
            skipped += 1
            continue

        lang = "en" if expr_field == "Word" else detect_language(expr)
        if lang not in ("ja", "en"):
            skipped += 1
            continue

        if is_sentence_heuristic(expr, language=lang, lookup_engine=lookup_engine):
            skipped += 1
            continue

        needs_pitch = bool(
            backfill_pitch
            and lang == "ja"
            and "PitchPosition" in fields
            and not _fval("PitchPosition")
        )
        audio_field = (
            "WordAudio"
            if "WordAudio" in fields
            else ("ExpressionAudio" if "ExpressionAudio" in fields else "")
        )
        needs_audio = bool(backfill_audio and audio_field and not _fval(audio_field))

        if not needs_pitch and not needs_audio:
            skipped += 1
            continue

        reading = _fval("ExpressionReading") if lang == "ja" else ""
        if lang == "ja" and not reading:
            furi = _fval("ExpressionFurigana")
            if furi:
                reading = furigana_to_reading(furi).strip()
        sentence = strip_bold_tags(_fval("Sentence")).strip()
        candidates.append(
            (nid, note_model, expr, reading, sentence, lang, audio_field, needs_pitch, needs_audio)
        )

    total = len(candidates)
    updated = 0
    pitch_updated = 0
    audio_updated = 0
    failed = 0
    last_error = ""
    editor_open_blocked = 0

    for idx, (
        nid,
        note_model,
        expr,
        reading,
        sentence,
        lang,
        audio_field,
        needs_pitch,
        needs_audio,
    ) in enumerate(candidates, 1):
        if cancel_event is not None and cancel_event.is_set():
            break
        if on_progress is not None:
            try:
                on_progress(idx, total, expr)
            except Exception:
                pass

        updates: dict[str, str] = {}
        card_errors: list[str] = []
        eff_reading = reading
        lres = None

        if lookup_engine is not None:
            try:
                lres = lookup_engine.lookup(expr)
                if lang == "ja" and not eff_reading and getattr(lres, "suggested_reading", ""):
                    eff_reading = str(lres.suggested_reading).strip()
            except Exception:
                lres = None

        got_pitch = False
        if needs_pitch:
            try:
                pitches = list(getattr(lres, "pitches", None) or [])
                is_va = False
                if not pitches and llm is not None:
                    hint, is_va = llm.analyze_pitch(
                        expr,
                        reading=eff_reading,
                        sentence=sentence,
                    )
                    pitches = safe_parse_pitch_hint(
                        hint,
                        reading=eff_reading,
                        source="AI",
                        is_verb_or_adj=is_va,
                    )
                if pitches:
                    pitch_html, pitch_cat = safe_format_pitch_fields(
                        pitches,
                        eff_reading,
                        is_verb_or_adj=is_va,
                    )
                    if pitch_html:
                        updates["PitchPosition"] = pitch_html
                        updates["PitchCategories"] = pitch_cat
                        got_pitch = True
            except Exception as exc:  # noqa: BLE001
                card_errors.append(f"pitch: {exc}")
                logger.warning("[批量补充:声调] (%d/%d) #%d %s 失败: %s", idx, total, nid, expr, exc)

        got_audio = False
        if needs_audio:
            try:
                audio_path: Path | None = None
                entries = list(getattr(lres, "exact_entries", None) or [])
                if db is not None:
                    try:
                        en_accent = (
                            getattr(getattr(audio_service, "config", None), "english_accent", "us")
                            if lang == "en"
                            else ""
                        )
                        audio_path = extract_local_mdx_audio(
                            db,
                            lookup_engine,
                            expr,
                            entries=entries,
                            preferred_accent=en_accent,
                        )
                    except Exception:
                        audio_path = None
                if audio_path is None and audio_service is not None:
                    if hasattr(audio_service, "fetch_audio_with_source"):
                        try:
                            audio_path, _src = audio_service.fetch_audio_with_source(
                                expr,
                                reading=eff_reading,
                                lang=lang,
                            )
                        except TypeError:
                            audio_path, _src = audio_service.fetch_audio_with_source(
                                expr,
                                reading=eff_reading,
                            )
                    elif hasattr(audio_service, "fetch_audio"):
                        try:
                            audio_path = audio_service.fetch_audio(
                                expr,
                                reading=eff_reading,
                                lang=lang,
                            )
                        except TypeError:
                            audio_path = audio_service.fetch_audio(expr, reading=eff_reading)
                if audio_path is not None and Path(audio_path).is_file():
                    stored = anki.store_media_file_from_path(audio_path)
                    updates[audio_field] = f"[sound:{stored}]"
                    got_audio = True
            except Exception as exc:  # noqa: BLE001
                card_errors.append(f"audio: {exc}")
                logger.warning("[批量补充:音频] (%d/%d) #%d %s 失败: %s", idx, total, nid, expr, exc)

        if updates:
            try:
                anki.update_note_fields(nid, updates, model_name=note_model)
                updated += 1
                if got_pitch:
                    pitch_updated += 1
                if got_audio:
                    audio_updated += 1
                logger.info(
                    "[批量补充] (%d/%d) #%d %s -> fields=%s",
                    idx,
                    total,
                    nid,
                    expr,
                    list(updates.keys()),
                )
            except Exception as exc:  # noqa: BLE001
                failed += 1
                err_txt = str(exc)
                last_error = err_txt
                if "close the affected editor" in err_txt.lower():
                    editor_open_blocked += 1
                logger.warning("[批量补充] (%d/%d) #%d %s 写回失败: %s", idx, total, nid, expr, exc)
        elif card_errors:
            failed += 1
            last_error = "; ".join(card_errors)
        else:
            skipped += 1

    return {
        "total": total,
        "updated": updated,
        "pitch_updated": pitch_updated,
        "audio_updated": audio_updated,
        "skipped": skipped,
        "failed": failed,
        "editor_open_blocked": editor_open_blocked,
        "last_error": last_error,
    }


def backfill_hiroba_pitch_accents(
    *,
    anki: Any,
    llm: Any,
    lookup_engine: Any | None = None,
    model_name: str = "Lapis",
    tag: str = "hiroba",
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, int]:
    """Backwards-compatible wrapper that backfills only pitch accents for ``model_name``."""
    res = backfill_hiroba_pitch_and_audio(
        anki=anki,
        llm=llm,
        lookup_engine=lookup_engine,
        model_names=(model_name or "Lapis",),
        tag=tag,
        backfill_pitch=True,
        backfill_audio=False,
        on_progress=on_progress,
    )
    return {
        "total": int(res["total"]),
        "updated": int(res["updated"]),
        "skipped": int(res["skipped"]),
        "failed": int(res["failed"]),
    }
