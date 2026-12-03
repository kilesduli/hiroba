"""UI-independent dictionary entry summarization, furigana/pitch helpers, and MDD audio extraction."""

from __future__ import annotations

import hashlib
import html
import logging
import re
from pathlib import Path
from typing import Any

from hiroba.config import get_cache_dir
from hiroba.models import (
    FrequencyEntry,
    LookupResult,
    PitchAccentEntry,
    TermEntry,
)
from hiroba.net import atomic_write_bytes
from hiroba.yomitan.furigana import (
    build_furigana,
    format_frequency_fields,
    format_glossary_html,
    format_pitch_fields,
    parse_pitch_hint,
)

logger = logging.getLogger(__name__)

_JA_VERB_OR_ADJ_EXACT_TAGS = frozenset(
    {"v1", "v5", "vk", "vs", "vz", "adj-i", "v", "vt", "vi", "動詞", "形容詞"}
)
_JA_VERB_OR_ADJ_TAG_PREFIXES: tuple[str, ...] = ("v5", "v1", "vs", "adj-i")


def is_japanese_verb_or_adj_entry(entry: TermEntry) -> bool:
    """Return True if a Japanese dictionary ``TermEntry`` is a verb or i-adjective."""
    tags = [t.lower() for t in (entry.rules + entry.definition_tags) if t]
    return any(
        t in _JA_VERB_OR_ADJ_EXACT_TAGS or t.startswith(_JA_VERB_OR_ADJ_TAG_PREFIXES)
        for t in tags
    )


def safe_build_furigana(expression: str, reading: str) -> str:
    """Build Anki Lapis bracket furigana."""
    return build_furigana(expression, reading)


def safe_format_glossary_html(entries: list[TermEntry]) -> str:
    """Format dictionary entries as Lapis-compatible glossary HTML."""
    return format_glossary_html(entries)


def safe_parse_pitch_hint(
    text: str,
    reading: str = "",
    source: str = "manual",
    is_verb_or_adj: bool = False,
) -> list[PitchAccentEntry]:
    """Parse user or LLM pitch text into PitchAccentEntry objects."""
    return parse_pitch_hint(text, reading=reading, source=source, is_verb_or_adj=is_verb_or_adj)


def safe_format_pitch_fields(
    pitches: list[PitchAccentEntry],
    reading: str,
    is_verb_or_adj: bool = False,
) -> tuple[str, str]:
    """Format pitch fields for Lapis (PitchPosition HTML, PitchCategories)."""
    return format_pitch_fields(pitches, reading, is_verb_or_adj=is_verb_or_adj)


def safe_format_frequency_fields(freqs: list[FrequencyEntry]) -> tuple[str, str]:
    """Format frequency fields for Lapis (Frequency HTML, FreqSort)."""
    return format_frequency_fields(freqs)


def get_selectable_english_senses(
    entry: TermEntry,
    *,
    sentence: str = "",
    use_external_tagger: bool = True,
) -> tuple[str | None, list[Any]]:
    """Return ``(matched_pos, ranked_sections)`` with ALL parsed senses for interactive picking."""
    from hiroba.dictionaries.parsers import parse_term_entry
    from hiroba.language import (
        detect_language,
        infer_english_pos_in_sentence,
    )

    if detect_language(entry.expression) != "en":
        return None, []

    parsed = parse_term_entry(entry)
    non_empty = [s for s in parsed.sections if s.pos and s.definitions]
    if not non_empty:
        return None, []

    sent_clean = (sentence or "").strip()
    matched_pos: str | None = None
    if len(non_empty) == 1:
        matched_pos = non_empty[0].pos
    elif sent_clean:
        matched_pos = infer_english_pos_in_sentence(
            entry.expression,
            sent_clean,
            [s.pos for s in non_empty],
            use_external_tagger=use_external_tagger,
        )

    if matched_pos:
        ranked = [s for s in non_empty if s.pos == matched_pos] + [
            s for s in non_empty if s.pos != matched_pos
        ]
    else:
        ranked = list(non_empty)
    return matched_pos, ranked


def summarize_entry_text(
    entry: TermEntry,
    max_items: int = 3,
    *,
    sentence: str = "",
    use_external_tagger: bool = True,
    filter_matched_pos: bool = True,
) -> str:
    """Build a readable plain-text definition summary via the unified dictionary parser registry."""
    from hiroba.dictionaries.parsers import parse_term_entry
    from hiroba.language import (
        detect_language,
        format_english_sections_summary,
        infer_english_pos_in_sentence,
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

        if matched_pos:
            ranked = [s for s in parsed.sections if s.pos == matched_pos] + [
                s for s in parsed.sections if s.pos != matched_pos
            ]
        else:
            ranked = list(parsed.sections)
        per_pos = 2 if len(ranked) > 1 else max_items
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
            atomic_write_bytes(out_path, raw_bytes)
        logger.debug(
            "[音频:MDD] 命中本地词典音频 (%s): %s -> %s (%d bytes)",
            ref.dictionary or "MDX",
            ref.uri,
            out_path.name,
            len(raw_bytes),
        )
        return out_path
    return None
