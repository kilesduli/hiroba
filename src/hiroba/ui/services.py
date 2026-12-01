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
    neighbor_pos_fn: Callable[[str], set[str]] | None = None,
) -> str:
    """Build a readable plain-text definition summary for MainDefinition.

    For English entries with structured multi-POS HTML (OALDPE / LDOCE5++),
    extracts per-POS definitions and ranks the POS matching ``sentence`` first.
    """
    from hiroba.language import (
        detect_language,
        extract_english_pos_sections,
        format_english_sections_summary,
        rank_english_pos_sections,
    )

    if detect_language(entry.expression) == "en" and entry.glossary_html:
        sections = extract_english_pos_sections([entry])
        if sections and any(s.definitions for s in sections):
            ranked = rank_english_pos_sections(
                sections,
                word=entry.expression,
                sentence=sentence,
                neighbor_pos_fn=neighbor_pos_fn,
            )
            per_pos = 1 if len(ranked) > 1 else max_items
            summary = format_english_sections_summary(ranked, max_defs_per_pos=per_pos)
            if summary:
                return summary

    parts = [g.strip() for g in entry.glossary_text if g and g.strip()]
    if parts:
        # For English MDX dictionaries (OALDPE / LDOCE5++), skip redundant header/IPA/Word-family lines
        if detect_language(entry.expression) == "en" and len(parts) > 3:
            expr_low = entry.expression.strip().lower()
            filtered: list[str] = []
            for p in parts:
                pl = p.lower()
                if pl == expr_low:
                    continue
                if pl in ("noun", "verb", "adjective", "adverb", "preposition", "conjunction", "pronoun", "interjection"):
                    continue
                if p.startswith("/") and p.endswith("/") and len(p) <= 48:
                    continue
                if pl.startswith(("word family", "related topics:", "opal ", "oxford ")) or p.isdigit():
                    continue
                filtered.append(p)
                if len(filtered) >= max_items:
                    break
            if filtered:
                return "\n".join(filtered)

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


def backfill_hiroba_pitch_accents(
    *,
    anki: Any,
    llm: Any,
    lookup_engine: Any | None = None,
    model_name: str = "Lapis",
    tag: str = "hiroba",
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, int]:
    """Backfill missing PitchPosition/PitchCategories for all Hiroba-mined Japanese word cards.

    Queries ``tag:<tag> note:"<model_name>"`` via AnkiConnect, skips cards that already have
    pitch accent, are Sentence cards, or are non-Japanese, and fills missing pitch via local
    pitch dictionaries first, then ``llm.analyze_pitch()`` (with exponential retry up to 32s).
    """
    import logging

    from hiroba.language import detect_language
    from hiroba.models import strip_bold_tags
    from hiroba.yomitan.furigana import furigana_to_reading

    log = logging.getLogger(__name__)
    safe_model = (model_name or "Lapis").replace("\\", "\\\\").replace('"', '\\"')
    query = f'tag:{tag} note:"{safe_model}"'
    note_ids = anki.find_notes(query)
    if not note_ids:
        return {"total": 0, "updated": 0, "skipped": 0, "failed": 0}

    infos = anki.notes_info(note_ids)

    candidates: list[tuple[int, str, str, str]] = []
    skipped = 0
    for info in infos:
        nid = int(info.get("noteId", 0))
        fields = info.get("fields") or {}

        def _fval(name: str) -> str:
            obj = fields.get(name)
            if isinstance(obj, dict):
                return str(obj.get("value") or "").strip()
            return str(obj or "").strip()

        if "PitchPosition" not in fields:
            skipped += 1
            continue
        if _fval("PitchPosition"):
            skipped += 1
            continue
        if _fval("IsSentenceCard"):
            skipped += 1
            continue

        expr = strip_bold_tags(_fval("Expression")).strip()
        if not expr or detect_language(expr) != "ja":
            skipped += 1
            continue

        is_sent = False
        if lookup_engine is not None and hasattr(lookup_engine, "is_sentence"):
            try:
                is_sent = bool(lookup_engine.is_sentence(expr))
            except Exception:
                is_sent = any(ch in expr for ch in ("。", "！", "？", "\n"))
        else:
            is_sent = any(ch in expr for ch in ("。", "！", "？", "\n"))
        if is_sent:
            skipped += 1
            continue

        reading = _fval("ExpressionReading")
        if not reading:
            furi = _fval("ExpressionFurigana")
            if furi:
                reading = furigana_to_reading(furi).strip()
        sentence = strip_bold_tags(_fval("Sentence")).strip()
        candidates.append((nid, expr, reading, sentence))

    total = len(candidates)
    updated = 0
    failed = 0

    for idx, (nid, expr, reading, sentence) in enumerate(candidates, 1):
        if on_progress is not None:
            try:
                on_progress(idx, total, expr)
            except Exception:
                pass
        try:
            eff_reading = reading
            pitches = []
            is_va = False

            # 1) Try local pitch accent dictionary & reading resolution first (0ms)
            if lookup_engine is not None:
                try:
                    lres = lookup_engine.lookup(expr)
                    if not eff_reading and lres.suggested_reading:
                        eff_reading = lres.suggested_reading.strip()
                    if lres.pitches:
                        pitches = list(lres.pitches)
                except Exception:
                    pass

            # 2) Fall back to LLM pitch analysis (with built-in 1..32s exponential retry)
            if not pitches:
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

            if not pitches:
                skipped += 1
                continue

            pitch_html, pitch_cat = safe_format_pitch_fields(
                pitches,
                eff_reading,
                is_verb_or_adj=is_va,
            )
            if not pitch_html:
                skipped += 1
                continue

            anki.update_note_fields(
                nid,
                {"PitchPosition": pitch_html, "PitchCategories": pitch_cat},
                model_name=model_name,
            )
            updated += 1
            log.info(
                "[批量补声调] (%d/%d) #%d %s -> %s (%s)",
                idx,
                total,
                nid,
                expr,
                pitch_html,
                pitch_cat,
            )
        except Exception as exc:  # noqa: BLE001
            failed += 1
            log.warning("[批量补声调] (%d/%d) #%d %s 失败: %s", idx, total, nid, expr, exc)

    return {"total": total, "updated": updated, "skipped": skipped, "failed": failed}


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
