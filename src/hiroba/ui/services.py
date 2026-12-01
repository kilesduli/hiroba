"""Service container and safe helper adapters for the Hiroba GTK4 UI."""

from __future__ import annotations

import html
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from hiroba.config import AppConfig
from hiroba.models import (
    FrequencyEntry,
    LookupResult,
    PitchAccentEntry,
    TermEntry,
)

# Kanji / Kana character detection for fallback furigana alignment
_KANJI_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf々ヶヵ]")
_KANA_RE = re.compile(r"^[\u3040-\u309f\u30a0-\u30ffー・]+$")


def _katakana_to_hiragana_fallback(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            out.append(chr(code - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def _build_furigana_fallback(expression: str, reading: str) -> str:
    expr = expression.strip()
    read = reading.strip()
    if not expr or not read:
        return expr
    if not _KANJI_RE.search(expr):
        return expr
    if _katakana_to_hiragana_fallback(expr) == _katakana_to_hiragana_fallback(read):
        return expr

    # Strip matching prefix kana
    h_expr = _katakana_to_hiragana_fallback(expr)
    h_read = _katakana_to_hiragana_fallback(read)

    prefix_len = 0
    while (
        prefix_len < len(expr)
        and prefix_len < len(read)
        and not _KANJI_RE.match(expr[prefix_len])
        and h_expr[prefix_len] == h_read[prefix_len]
    ):
        prefix_len += 1

    suffix_len = 0
    while (
        suffix_len < (len(expr) - prefix_len)
        and suffix_len < (len(read) - prefix_len)
        and not _KANJI_RE.match(expr[len(expr) - 1 - suffix_len])
        and h_expr[len(expr) - 1 - suffix_len] == h_read[len(read) - 1 - suffix_len]
    ):
        suffix_len += 1

    prefix = expr[:prefix_len]
    suffix = expr[len(expr) - suffix_len :] if suffix_len else ""
    core_expr = expr[prefix_len : len(expr) - suffix_len if suffix_len else len(expr)]
    core_read = read[prefix_len : len(read) - suffix_len if suffix_len else len(read)]

    if not core_expr or not core_read:
        return f"{expr}[{read}]"

    spacer = " " if prefix else ""
    return f"{prefix}{spacer}{core_expr}[{core_read}]{suffix}"


def safe_build_furigana(expression: str, reading: str) -> str:
    """Build Anki Lapis bracket furigana using yomitan.furigana if available."""
    try:
        from hiroba.yomitan.furigana import build_furigana

        return build_furigana(expression, reading)
    except Exception:
        return _build_furigana_fallback(expression, reading)


def safe_format_glossary_html(entries: list[TermEntry]) -> str:
    """Format Yomitan entries as Lapis-compatible glossary HTML."""
    try:
        from hiroba.yomitan.furigana import format_glossary_html

        return format_glossary_html(entries)
    except Exception:
        if not entries:
            return ""
        items: list[str] = []
        for entry in entries:
            dict_badge = f"<i>({html.escape(entry.dictionary)})</i> " if entry.dictionary else ""
            if entry.glossary_html:
                body = entry.glossary_html
            else:
                body = "; ".join(html.escape(g) for g in entry.glossary_text if g)
            items.append(f"<li>{dict_badge}{body}</li>")
        return f'<div style="text-align: left;" class="yomitan-glossary"><ol>{"".join(items)}</ol></div>'


def safe_parse_pitch_hint(
    text: str,
    reading: str = "",
    source: str = "manual",
    is_verb_or_adj: bool = False,
) -> list[PitchAccentEntry]:
    """Parse user or LLM pitch text into PitchAccentEntry objects."""
    try:
        from hiroba.yomitan.furigana import parse_pitch_hint

        return parse_pitch_hint(text, reading=reading, source=source, is_verb_or_adj=is_verb_or_adj)
    except Exception:
        entries: list[PitchAccentEntry] = []
        seen: set[int] = set()
        for m in re.finditer(r"\d+", text or ""):
            pos = int(m.group(0))
            if 0 <= pos <= 30 and pos not in seen:
                seen.add(pos)
                entries.append(PitchAccentEntry(dictionary=source, reading=reading, position=pos))
        return entries


def safe_format_pitch_fields(
    pitches: list[PitchAccentEntry],
    reading: str,
    is_verb_or_adj: bool = False,
) -> tuple[str, str]:
    """Format pitch fields for Lapis (PitchPosition HTML, PitchCategories)."""
    try:
        from hiroba.yomitan.furigana import format_pitch_fields

        return format_pitch_fields(pitches, reading, is_verb_or_adj=is_verb_or_adj)
    except Exception:
        if not pitches:
            return "", ""
        positions = []
        categories = []
        mora_len = max(1, len(reading))
        for p in pitches:
            positions.append(f"<span>[{p.position}]</span>")
            if p.position == 0:
                cat = "heiban"
            elif is_verb_or_adj:
                cat = "kifuku"
            elif p.position == 1:
                cat = "atamadaka"
            elif p.position >= mora_len:
                cat = "odaka"
            else:
                cat = "nakadaka"
            if cat not in categories:
                categories.append(cat)
        return "".join(positions), ",".join(categories)


def safe_format_frequency_fields(freqs: list[FrequencyEntry]) -> tuple[str, str]:
    """Format frequency fields for Lapis (Frequency HTML, FreqSort)."""
    try:
        from hiroba.yomitan.furigana import format_frequency_fields

        return format_frequency_fields(freqs)
    except Exception:
        if not freqs:
            return "", ""
        parts = [
            f"<span>{html.escape(f.dictionary)}: {html.escape(f.display_value)}</span>"
            for f in freqs
        ]
        numeric = [f.value for f in freqs if f.value is not None]
        freq_sort = str(min(numeric)) if numeric else ""
        return " ".join(parts), freq_sort


def summarize_entry_text(
    entry: TermEntry,
    max_items: int = 3,
    *,
    sentence: str = "",
    use_external_tagger: bool = True,
    filter_matched_pos: bool = True,
) -> str:
    """Build a readable plain-text definition summary via the unified dictionary parser registry.

    For English entries with structured multi-POS sections (OALDPE / LDOCE5++ / custom parsers):
    - When ``sentence`` context confidently identifies a POS (and ``filter_matched_pos=True``),
      returns ONLY that matched POS's definitions (up to ``max_items``) so cards stay focused.
    - When no sentence is provided (single-word lookup) or POS is ambiguous, returns all POS
      sections cleanly formatted.
    """
    from hiroba.dictionaries.parsers import parse_term_entry
    from hiroba.language import (
        detect_language,
        format_english_sections_summary,
        infer_english_pos_in_sentence,
        rank_english_pos_sections,
    )

    is_en = detect_language(entry.expression) == "en"
    parsed = parse_term_entry(entry)

    if is_en and parsed.sections and any(s.definitions for s in parsed.sections):
        sent_clean = (sentence or "").strip()
        matched_pos: str | None = None
        if sent_clean and len(parsed.sections) > 1:
            matched_pos = infer_english_pos_in_sentence(
                entry.expression,
                sent_clean,
                [s.pos for s in parsed.sections],
                use_external_tagger=use_external_tagger,
            )

        if matched_pos and filter_matched_pos:
            selected_sections = [s for s in parsed.sections if s.pos == matched_pos and s.definitions]
            if selected_sections:
                summary = format_english_sections_summary(
                    selected_sections,
                    max_defs_per_pos=max_items,
                    always_show_pos_prefix=True,
                )
                if summary:
                    return summary

        ranked = rank_english_pos_sections(
            parsed.sections,
            word=entry.expression,
            sentence=sent_clean,
            use_external_tagger=use_external_tagger,
        )
        per_pos = 1 if len(ranked) > 1 else max_items
        summary = format_english_sections_summary(ranked, max_defs_per_pos=per_pos)
        if summary:
            return summary

    parts = parsed.clean_lines if (is_en and parsed.clean_lines) else [
        g.strip() for g in entry.glossary_text if g and g.strip()
    ]
    if parts:
        selected = parts[:max_items]
        use_newlines = len(selected) > 1 and any(
            ("\n" in p)
            or (len(p) >= 16)
            or any(ch in p for ch in ("。", "．", "【", "［", "¶"))
            for p in selected
        )
        sep = "\n" if use_newlines else "；"
        return sep.join(selected)
    if entry.glossary_html:
        plain = re.sub(r"<[^>]+>", " ", entry.glossary_html)
        plain = re.sub(r"\s+", " ", html.unescape(plain)).strip()
        return plain[:200]
    return ""


def summarize_compound_result(result: LookupResult) -> str:
    """Build a readable summary string for compound word components."""
    lines: list[str] = []
    for comp in result.components:
        reading_part = f" [{comp.reading}]" if comp.reading else ""
        summary_part = f": {comp.summary}" if comp.summary else ""
        lines.append(f"{comp.text}{reading_part}{summary_part}")
    return "\n".join(lines)


def extract_local_mdx_audio(
    db: Any | None,
    lookup_engine: Any | None,
    expr: str,
    entries: list[Any] | None = None,
    *,
    preferred_accent: str = "",
) -> Path | None:
    """Extract word pronunciation directly from sibling ``.mdd`` files (zero network calls)."""
    import hashlib
    import logging

    from hiroba.config import get_cache_dir
    from hiroba.dictionaries.parsers import extract_audio_refs_from_entries

    if db is None or not hasattr(db, "extract_mdx_resource") or not expr:
        return None

    eff_entries = list(entries or [])
    if not eff_entries and lookup_engine is not None:
        try:
            lres = lookup_engine.lookup(expr)
            eff_entries = list(lres.exact_entries or [])
        except Exception:
            eff_entries = []

    if not eff_entries:
        return None

    audio_refs = extract_audio_refs_from_entries(
        eff_entries,
        limit=4,
        preferred_accent=preferred_accent,
    )
    if not audio_refs:
        return None

    log = logging.getLogger(__name__)
    cache_dir = get_cache_dir() / "audio"
    cache_dir.mkdir(parents=True, exist_ok=True)
    for ref in audio_refs:
        extracted = db.extract_mdx_resource(ref.uri, dictionary_title=ref.dictionary)
        if not extracted:
            continue
        raw_bytes, ext = extracted
        if not raw_bytes:
            continue
        digest = hashlib.sha256(f"{ref.dictionary}:{ref.uri}".encode("utf-8")).hexdigest()[:16]
        out_path = cache_dir / f"audio_mdx_{digest}{ext}"
        if not out_path.is_file() or out_path.stat().st_size != len(raw_bytes):
            out_path.write_bytes(raw_bytes)
        log.debug(
            "[音频:MDD] 命中本地词典音频 (%s): %s -> %s (%d bytes)",
            ref.dictionary or "MDX",
            ref.uri,
            out_path.name,
            len(raw_bytes),
        )
        return out_path
    return None


def resolve_audio_field_name(
    anki: Any | None,
    *,
    model_name: str = "",
    language: str = "ja",
) -> str:
    """Determine the target Anki word-audio field name (``WordAudio`` or ``ExpressionAudio``)."""
    if anki is not None and model_name and hasattr(anki, "model_field_names"):
        try:
            fnames = anki.model_field_names(model_name)
            if "WordAudio" in fnames:
                return "WordAudio"
            if "ExpressionAudio" in fnames:
                return "ExpressionAudio"
            if fnames:
                return ""
        except Exception:
            pass
    model_low = (model_name or "").strip().lower()
    if language == "en" and model_low == "basic":
        return ""
    if language == "en" and model_low != "lapis":
        return "WordAudio"
    return "ExpressionAudio"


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
    import logging

    log = logging.getLogger(__name__)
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
            log.debug("[音频:MDD] 本地词典音频提取失败，回退在线音源: %s", exc)

    if audio_service is None:
        return None, "", eff_reading

    online_req = "auto" if source == "mdx" else (source or "auto")

    # JPod101 requires kana reading; resolve via local dictionary when omitted
    if language == "ja" and not eff_reading and clean_expr and lookup_engine is not None:
        try:
            lres = lookup_engine.lookup(clean_expr)
            if getattr(lres, "suggested_reading", ""):
                eff_reading = str(lres.suggested_reading).strip()
                log.debug("[音频] 自动补全读音用于拉取音频: %r -> %r", clean_expr, eff_reading)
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
) -> dict[str, int]:
    """Backfill missing PitchPosition/PitchCategories and/or word audio for Hiroba-mined cards.

    Scans ``tag:<tag> note:"<model>"`` across configured Japanese & English models (e.g.
    ``Lapis`` and ``Hiroba English``), skips sentence cards, and fills:
    - Japanese pitch accent (local pitch dict -> ``llm.analyze_pitch()`` with 1..32s retry)
    - Word pronunciation audio (local MDX/MDD audio first -> ``audio_service`` online fallback)
    """
    import logging

    from hiroba.language import detect_language
    from hiroba.models import strip_bold_tags
    from hiroba.yomitan.furigana import furigana_to_reading

    log = logging.getLogger(__name__)
    raw_models: list[str] = []
    if model_names:
        raw_models.extend(str(m).strip() for m in model_names if str(m).strip())
    elif model_name:
        raw_models.append(str(model_name).strip())
    else:
        raw_models.extend(["Lapis", "Hiroba English"])

    # Deduplicate model names preserving order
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
        }

    infos = anki.notes_info(note_ids)

    # (nid, note_model, expr, reading, sentence, lang, audio_field, needs_pitch, needs_audio)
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

        is_sent = False
        if lang == "ja":
            if lookup_engine is not None and hasattr(lookup_engine, "is_sentence"):
                try:
                    is_sent = bool(lookup_engine.is_sentence(expr))
                except Exception:
                    is_sent = any(ch in expr for ch in ("。", "！", "？", "\n"))
            else:
                is_sent = any(ch in expr for ch in ("。", "！", "？", "\n"))
        else:
            is_sent = ("\n" in expr) or (len(expr.split()) >= 5 and any(ch in expr for ch in (".", "!", "?")))
        if is_sent:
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

        # 1) Backfill Japanese pitch accent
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
                log.warning("[批量补充:声调] (%d/%d) #%d %s 失败: %s", idx, total, nid, expr, exc)

        # 2) Backfill word audio (local MDD first -> online audio service)
        got_audio = False
        if needs_audio:
            try:
                entries = list(getattr(lres, "exact_entries", None) or [])
                en_accent = (
                    getattr(getattr(audio_service, "config", None), "english_accent", "us")
                    if lang == "en"
                    else ""
                )
                audio_path, _src, _r = resolve_word_audio_file(
                    expr,
                    reading=eff_reading,
                    language=lang,
                    source="auto",
                    try_mdx=True,
                    db=db,
                    lookup_engine=lookup_engine,
                    audio_service=audio_service,
                    entries=entries,
                    preferred_accent=en_accent,
                )
                if audio_path is not None and Path(audio_path).is_file():
                    stored = anki.store_media_file_from_path(audio_path)
                    updates[audio_field] = f"[sound:{stored}]"
                    got_audio = True
            except Exception as exc:  # noqa: BLE001
                card_errors.append(f"audio: {exc}")
                log.warning("[批量补充:音频] (%d/%d) #%d %s 失败: %s", idx, total, nid, expr, exc)

        if updates:
            try:
                anki.update_note_fields(nid, updates, model_name=note_model)
                updated += 1
                if got_pitch:
                    pitch_updated += 1
                if got_audio:
                    audio_updated += 1
                log.info(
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
                log.warning("[批量补充] (%d/%d) #%d %s 写回失败: %s", idx, total, nid, expr, exc)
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
        "total": res["total"],
        "updated": res["updated"],
        "skipped": res["skipped"],
        "failed": res["failed"],
    }


def default_run_async(
    fn: Callable[[], Any],
    on_success: Callable[[Any], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> None:
    """Run blocking work on a daemon thread and dispatch callbacks via GLib.idle_add."""
    from gi.repository import GLib

    def _worker() -> None:
        try:
            res = fn()
        except Exception as exc:  # noqa: BLE001
            if on_error is not None:
                GLib.idle_add(lambda e=exc: (on_error(e), False)[1])
        else:
            if on_success is not None:
                GLib.idle_add(lambda r=res: (on_success(r), False)[1])

    threading.Thread(target=_worker, daemon=True).start()


def default_detect_ocr_backends(config: AppConfig) -> list[dict[str, Any]]:
    try:
        from hiroba.ocr import detect_available_backends

        return detect_available_backends(config)
    except Exception:
        return [
            {
                "id": "vision_llm",
                "name": "Vision LLM (OpenAI 兼容)",
                "available": bool(config.llm_api_key),
                "detail": "已配置 API Key" if config.llm_api_key else "未配置 LLM API Key",
            },
            {
                "id": "tesseract",
                "name": "Tesseract OCR",
                "available": False,
                "detail": "OCR 模块未加载",
            },
        ]


def default_capture_screenshot() -> Path:
    from hiroba.ocr import capture_area_screenshot

    return capture_area_screenshot()


def default_clipboard_image() -> Path | None:
    from hiroba.ocr import get_clipboard_image

    return get_clipboard_image()


def default_clipboard_text() -> str | None:
    from hiroba.ocr import get_clipboard_text

    return get_clipboard_text()


def default_run_ocr(image_path: Path | str, config: AppConfig, backend: str | None = None) -> Any:
    from hiroba.ocr import run_ocr

    return run_ocr(image_path, config, backend=backend)


def default_detect_audio_sources(config: AppConfig) -> dict[str, dict[str, Any]]:
    try:
        from hiroba.audio import detect_available_audio_sources

        return detect_available_audio_sources(config)
    except Exception:
        return {}


@dataclass
class UIServices:
    """Dependency-injection bundle connecting MainWindow / SettingsDialog to backends."""

    config: AppConfig = field(default_factory=AppConfig)
    db: Any | None = None
    lookup_engine: Any | None = None
    anki: Any | None = None
    llm: Any | None = None
    audio: Any | None = None
    bridge: Any | None = None
    ocr_capture_fn: Callable[[], Path] = default_capture_screenshot
    ocr_clipboard_fn: Callable[[], Path | None] = default_clipboard_image
    clipboard_text_fn: Callable[[], str | None] = default_clipboard_text
    ocr_run_fn: Callable[[Path | str, AppConfig, str | None], Any] = default_run_ocr
    ocr_detect_fn: Callable[[AppConfig], list[dict[str, Any]]] = default_detect_ocr_backends
    audio_detect_fn: Callable[[AppConfig], dict[str, dict[str, Any]]] = default_detect_audio_sources
    on_config_changed: Callable[[AppConfig], None] | None = None
    run_async: Callable[
        [Callable[[], Any], Callable[[Any], None] | None, Callable[[Exception], None] | None],
        None,
    ] = default_run_async
