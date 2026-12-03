"""Hybrid morphological + dictionary DP compound decomposition for Japanese lookups."""

from __future__ import annotations

import logging
from typing import Any, Callable

from hiroba.models import CompoundComponent, LookupResult, TermEntry
from hiroba.yomitan.database import DictionaryDatabase
from hiroba.yomitan.deinflector import DeinflectionCandidate, deinflect
from hiroba.yomitan.furigana import (
    build_furigana,
    has_kanji,
    is_kana,
    is_katakana_char,
    katakana_to_hiragana,
)
from hiroba.yomitan.sentence import _SENTENCE_BREAKS, _join_furigana_parts
from hiroba.yomitan.tokenizer import MorphTokenizer

logger = logging.getLogger(__name__)

_MAX_COMPOUND_SPAN = 16
_NUMBER_CHARS = frozenset("一二三四五六七八九十百千万億兆何数0123456789０１２３４５６７８９")

_SUFFIX_TAGS = frozenset({"suf", "n-suf", "adj-f", "接尾", "接尾辞", "suffix"})
_PREFIX_TAGS = frozenset({"pref", "n-pref", "接頭", "接頭辞", "prefix"})
_COUNTER_TAGS = frozenset({"ctr", "助数詞", "counter"})

# Productive single-kanji suffixes and their preferred compound readings
_PRODUCTIVE_SUFFIX_READINGS: dict[str, tuple[str, ...]] = {
    "人": ("じん",),
    "的": ("てき",),
    "化": ("か",),
    "性": ("せい",),
    "者": ("しゃ",),
    "家": ("か",),
    "員": ("いん",),
    "館": ("かん",),
    "店": ("てん",),
    "語": ("ご",),
    "学": ("がく",),
    "風": ("ふう",),
    "中": ("ちゅう",),
    "後": ("ご",),
    "力": ("りょく",),
    "感": ("かん",),
    "率": ("りつ",),
    "別": ("べつ",),
    "式": ("しき",),
    "製": ("せい",),
    "産": ("さん",),
    "用": ("よう",),
    "代": ("だい",),
    "料": ("りょう",),
    "費": ("ひ",),
    "所": ("しょ",),
    "場": ("じょう",),
    "室": ("しつ",),
    "長": ("ちょう",),
    "生": ("せい",),
    "界": ("かい",),
    "系": ("けい",),
    "型": ("がた",),
}

_HOVER_EXTEND_SUFFIXES = frozenset(
    {
        "人",
        "的",
        "化",
        "性",
        "者",
        "員",
        "館",
        "店",
        "語",
        "式",
        "製",
        "用",
        "感",
        "率",
    }
)


def _is_katakana_word(text: str) -> bool:
    return bool(text) and all(is_katakana_char(c) or c == "ー" for c in text)


def _inflected_reading(surface: str, base_expr: str, base_reading: str) -> str:
    """Derive the reading of an inflected surface form from its dictionary form."""
    if not base_reading:
        return surface
    if surface == base_expr:
        return base_reading

    prefix_len = 0
    for c1, c2 in zip(surface, base_expr):
        if c1 == c2:
            prefix_len += 1
        else:
            break

    if prefix_len == 0:
        return base_reading

    expr_tail = base_expr[prefix_len:]
    surf_tail = surface[prefix_len:]
    expr_tail_hira = katakana_to_hiragana(expr_tail, keep_prolonged=False)
    base_read_hira = katakana_to_hiragana(base_reading, keep_prolonged=False)
    if expr_tail_hira and base_read_hira.endswith(expr_tail_hira):
        stem_read = base_reading[: len(base_reading) - len(expr_tail)]
        return stem_read + surf_tail
    return base_reading


def rank_component_entries(
    seg_text: str,
    entries: list[TermEntry],
    prev_text: str,
    next_text: str,
) -> list[TermEntry]:
    """Rank candidate TermEntries for a segment inside a compound word."""
    if len(entries) <= 1:
        return list(entries)

    is_after_kanji_or_noun = bool(prev_text) and (
        has_kanji(prev_text[-1]) or _is_katakana_word(prev_text)
    )
    is_after_number = bool(prev_text) and prev_text[-1] in _NUMBER_CHARS
    is_suffix_pos = bool(prev_text) and has_kanji(seg_text)
    is_prefix_pos = (
        not prev_text
        and bool(next_text)
        and has_kanji(seg_text)
        and has_kanji(next_text[0])
    )

    scored: list[tuple[float, int, TermEntry]] = []
    for idx, entry in enumerate(entries):
        score = -float(idx)
        if entry.expression == seg_text:
            score += 50.0

        # Strongly prefer entries that actually supply a kana reading for kanji segments
        # (avoids picking MDX cross-reference stub entries like "☞ -にん【人】" with empty reading)
        if has_kanji(seg_text):
            if entry.reading and not has_kanji(entry.reading):
                score += 120.0
            else:
                score -= 150.0

        tags_lower = {
            t.lower() for t in (entry.definition_tags + entry.term_tags + entry.rules)
        }
        reading_hira = katakana_to_hiragana(entry.reading or entry.expression)
        gloss_joined = " ".join(entry.glossary_text).lower()

        if is_suffix_pos:
            if seg_text == "人":
                if is_after_number:
                    if reading_hira == "にん":
                        score += 220.0
                elif is_after_kanji_or_noun:
                    if reading_hira == "じん":
                        score += 220.0
            else:
                pref_readings = _PRODUCTIVE_SUFFIX_READINGS.get(seg_text)
                if pref_readings and reading_hira in pref_readings:
                    score += 180.0

            if tags_lower & _SUFFIX_TAGS:
                score += 120.0
            if is_after_number and (tags_lower & _COUNTER_TAGS):
                score += 120.0
            if any(
                kw in gloss_joined
                for kw in ("suffix", "接尾", "-ian", "nationality", "person of")
            ):
                score += 60.0

        if is_prefix_pos and (tags_lower & _PREFIX_TAGS):
            score += 120.0

        scored.append((score, idx, entry))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [entry for _, _, entry in scored]


def build_compound_result(
    db: DictionaryDatabase,
    query: str,
    components: list[CompoundComponent],
) -> LookupResult:
    """Build a compound-fallback LookupResult with combined reading, furigana, pitch, and frequency."""
    suggested_reading = "".join(c.reading for c in components)
    suggested_furigana = _join_furigana_parts([c.furigana for c in components])
    pitches = db.find_pitch_accents(query, suggested_reading)
    frequencies = db.find_frequencies(query, suggested_reading)
    return LookupResult(
        query=query,
        exact_entries=[],
        components=components,
        suggested_reading=suggested_reading,
        suggested_furigana=suggested_furigana,
        pitches=pitches,
        frequencies=frequencies,
        is_compound_fallback=True,
    )


def decompose_compound(
    db: DictionaryDatabase,
    text: str,
    *,
    index_rows_fn: Callable[
        [list[dict[str, Any]], list[dict[str, Any]]],
        tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]],
    ],
    resolve_candidates_fn: Callable[
        [
            str,
            list[DeinflectionCandidate],
            dict[str, list[dict[str, Any]]],
            dict[str, list[dict[str, Any]]],
            int,
        ],
        list[TermEntry],
    ],
) -> LookupResult:
    """Segment a compound word or sentence via DP and combine readings/furigana."""
    n = len(text)
    span_cands: dict[tuple[int, int], list[DeinflectionCandidate]] = {}
    all_exprs: list[str] = []
    all_kana: list[str] = []

    for i in range(n):
        max_j = min(n, i + _MAX_COMPOUND_SPAN)
        for j in range(i + 1, max_j + 1):
            sub = text[i:j]
            if any(ch in "\n\r" for ch in sub):
                break
            # Only run deinflection on multi-char spans ending in kana
            if len(sub) >= 2 and len(sub) <= 12 and is_kana(sub[-1]):
                cands = deinflect(sub, max_depth=3)
            else:
                cands = [DeinflectionCandidate(term=sub)]
            span_cands[(i, j)] = cands
            for c in cands:
                all_exprs.append(c.term)
                if is_kana(c.term):
                    all_kana.append(katakana_to_hiragana(c.term, keep_prolonged=False))

    expr_rows = db.find_terms_by_expressions(all_exprs, language="ja")
    kana_rows = db.find_terms_by_readings(all_kana, language="ja")
    expr_index, kana_index = index_rows_fn(expr_rows, kana_rows)

    span_entries: dict[tuple[int, int], list[TermEntry]] = {}
    for span, cands in span_cands.items():
        sub = text[span[0] : span[1]]
        matched = resolve_candidates_fn(sub, cands, expr_index, kana_index, 10)
        if matched:
            span_entries[span] = matched

    if span_entries:
        summary_hits = ", ".join(
            f"{text[s:e]}({len(v)}条:{v[0].reading or '无读音'}@{v[0].dictionary})"
            for (s, e), v in sorted(span_entries.items(), key=lambda kv: (kv[0][0], -(kv[0][1] - kv[0][0])))
        )
        logger.debug("[分词] %r 子串命中: %s", text, summary_hits)
    else:
        logger.debug("[分词] %r 没有任何子串在已启用词典中命中", text)

    # Dynamic programming for optimal segmentation
    neg_inf = float("-inf")
    dp: list[float] = [neg_inf] * (n + 1)
    prev: list[int] = [-1] * (n + 1)
    dp[0] = 0.0

    for i in range(n):
        if dp[i] == neg_inf:
            continue
        max_j = min(n, i + _MAX_COMPOUND_SPAN)
        for j in range(i + 1, max_j + 1):
            entries = span_entries.get((i, j))
            if entries:
                sub = text[i:j]
                length = j - i
                top = entries[0]
                seg_score = float(length * length * 20)
                if not top.deinflection_reasons and top.expression == sub:
                    seg_score += 12.0
                elif not top.deinflection_reasons:
                    seg_score += 6.0
                if has_kanji(sub):
                    seg_score += 5.0
                if any(e.reading and not has_kanji(e.reading) for e in entries):
                    seg_score += 8.0
                # Japanese compound preference: [multi-kanji stem] + [productive 1-kanji suffix]
                # e.g., 中国 + 人 beats 中 + 国人
                if (
                    length == 1
                    and i >= 2
                    and sub in _PRODUCTIVE_SUFFIX_READINGS
                    and has_kanji(text[i - 1])
                ):
                    seg_score += 18.0
                if length >= 2:
                    seg_score += (n - i) * 0.15
                seg_score += max(-10.0, min(50.0, float(top.score))) * 0.01

                cand_score = dp[i] + seg_score
                if cand_score > dp[j]:
                    dp[j] = cand_score
                    prev[j] = i

        # Always allow single-character fallback step
        ch = text[i]
        if ch.isspace() or ch in _SENTENCE_BREAKS:
            fallback_penalty = -2.0
        elif is_kana(ch):
            fallback_penalty = -5.0
        else:
            fallback_penalty = -60.0
        cand_score = dp[i] + fallback_penalty
        if cand_score > dp[i + 1]:
            dp[i + 1] = cand_score
            prev[i + 1] = i

    # Reconstruct segments
    spans: list[tuple[int, int]] = []
    pos = n
    while pos > 0 and prev[pos] != -1:
        p = prev[pos]
        spans.append((p, pos))
        pos = p
    spans.reverse()

    matched_any = any(span in span_entries for span in spans)
    if not matched_any:
        return LookupResult(
            query=text,
            exact_entries=[],
            components=[],
            suggested_reading=text if is_kana(text) else "",
            suggested_furigana=text,
            is_compound_fallback=False,
        )

    components: list[CompoundComponent] = []
    for idx, (s_start, s_end) in enumerate(spans):
        seg_text = text[s_start:s_end]
        entries = span_entries.get((s_start, s_end), [])
        prev_text = text[spans[idx - 1][0] : spans[idx - 1][1]] if idx > 0 else ""
        next_text = (
            text[spans[idx + 1][0] : spans[idx + 1][1]]
            if idx + 1 < len(spans)
            else ""
        )

        if entries:
            reordered = rank_component_entries(
                seg_text, entries, prev_text=prev_text, next_text=next_text
            )
            chosen = reordered[0]
            if chosen.deinflection_reasons and seg_text != chosen.expression:
                comp_reading = _inflected_reading(
                    seg_text, chosen.expression, chosen.reading or chosen.expression
                )
            else:
                comp_reading = chosen.reading or chosen.expression
            comp_furigana = build_furigana(seg_text, comp_reading)
            summary = "; ".join(chosen.glossary_text[:2])
            if len(summary) > 120:
                summary = summary[:117] + "..."
            components.append(
                CompoundComponent(
                    text=seg_text,
                    reading=comp_reading,
                    furigana=comp_furigana,
                    summary=summary,
                    entries=reordered,
                )
            )
        else:
            components.append(
                CompoundComponent(
                    text=seg_text,
                    reading=seg_text,
                    furigana=seg_text,
                    summary="",
                    entries=[],
                )
            )

    res = build_compound_result(db, text, components)
    logger.debug(
        "[分词] %r 最终切分 (score=%.1f): %s -> 读音=%r, 振假名=%r",
        text,
        dp[n],
        " + ".join(f"{c.text}[{c.reading}]" for c in components),
        res.suggested_reading,
        res.suggested_furigana,
    )
    return res


def decompose_with_tokenizer(
    db: DictionaryDatabase,
    text: str,
    tok: MorphTokenizer,
    *,
    raw_tokens: list[Any] | None = None,
    index_rows_fn: Callable[
        [list[dict[str, Any]], list[dict[str, Any]]],
        tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]],
    ],
    resolve_candidates_fn: Callable[
        [
            str,
            list[DeinflectionCandidate],
            dict[str, list[dict[str, Any]]],
            dict[str, list[dict[str, Any]]],
            int,
        ],
        list[TermEntry],
    ],
    decompose_compound_fn: Callable[[str], LookupResult],
) -> LookupResult | None:
    """Hybrid decomposition: MeCab/Sudachi segmentation + readings merged with imported dictionaries."""
    if raw_tokens is None:
        raw_tokens = tok.tokenize(text)
    if not raw_tokens:
        return None

    logger.debug(
        "[形态素:%s] %r -> %s",
        tok.backend_name,
        text,
        " + ".join(
            f"{t.surface}[{t.reading or '?'}]({t.pos or '-'})"
            for t in raw_tokens
        ),
    )

    # Collect 2-token and 3-token merged candidates so dictionary entries (e.g. 食べ物 / お願い)
    # can reunite over-split morphemes while keeping MeCab's readings.
    merge_exprs: list[str] = []
    n_tok = len(raw_tokens)
    for i in range(n_tok):
        for span_len in (2, 3):
            if i + span_len > n_tok:
                continue
            slice_toks = raw_tokens[i : i + span_len]
            if any(
                t.pos in ("記号", "補助記号")
                or any(ch in _SENTENCE_BREAKS or ch.isspace() for ch in t.surface)
                for t in slice_toks
            ):
                continue
            joined = "".join(t.surface for t in slice_toks)
            if joined != text:
                merge_exprs.append(joined)

    # Batch-fetch every single token's surface and base_form from imported dictionaries
    single_exprs: list[str] = []
    single_kana: list[str] = []
    for t in raw_tokens:
        single_exprs.append(t.surface)
        if t.base_form and t.base_form != t.surface:
            single_exprs.append(t.base_form)
        if is_kana(t.surface):
            single_kana.append(katakana_to_hiragana(t.surface, keep_prolonged=False))

    expr_rows = db.find_terms_by_expressions(merge_exprs + single_exprs, language="ja")
    kana_rows = db.find_terms_by_readings(single_kana, language="ja")
    expr_index, kana_index = index_rows_fn(expr_rows, kana_rows)

    # Dictionary-guided merge pass (greedy longest 3 -> 2 -> 1)
    merged_segments: list[tuple[str, str, str, list[TermEntry]]] = []
    i = 0
    while i < n_tok:
        did_merge = False
        for span_len in (3, 2):
            if i + span_len > n_tok:
                continue
            slice_toks = raw_tokens[i : i + span_len]
            if any(
                t.pos in ("記号", "補助記号")
                or any(ch in _SENTENCE_BREAKS or ch.isspace() for ch in t.surface)
                for t in slice_toks
            ):
                continue
            joined = "".join(t.surface for t in slice_toks)
            if joined == text:
                continue
            cands = [DeinflectionCandidate(term=joined)]
            entries = resolve_candidates_fn(joined, cands, expr_index, kana_index, 6)
            if entries:
                morph_read = "".join(t.reading or t.surface for t in slice_toks)
                merged_segments.append((joined, joined, morph_read, entries))
                logger.debug(
                    "[词典合并] %s -> 合并为词典词条 %r (%d 条 @ %s)",
                    " + ".join(t.surface for t in slice_toks),
                    joined,
                    len(entries),
                    entries[0].dictionary,
                )
                i += span_len
                did_merge = True
                break
        if did_merge:
            continue

        t = raw_tokens[i]
        cands = [DeinflectionCandidate(term=t.surface)]
        if t.base_form and t.base_form != t.surface:
            cands.append(DeinflectionCandidate(term=t.base_form, reasons=[t.pos or "原形"]))
        entries = resolve_candidates_fn(t.surface, cands, expr_index, kana_index, 8)
        merged_segments.append((t.surface, t.base_form, t.reading, entries))
        i += 1

    # Build CompoundComponents combining MeCab readings with dictionary definitions
    components: list[CompoundComponent] = []
    dict_hit_notes: list[str] = []

    for idx, (seg_text, _base_form, morph_read, entries) in enumerate(merged_segments):
        prev_text = merged_segments[idx - 1][0] if idx > 0 else ""
        next_text = merged_segments[idx + 1][0] if idx + 1 < len(merged_segments) else ""

        reordered = (
            rank_component_entries(seg_text, entries, prev_text=prev_text, next_text=next_text)
            if entries
            else []
        )
        chosen = reordered[0] if reordered else None

        if morph_read and not has_kanji(morph_read):
            comp_reading = morph_read
        elif chosen is not None and chosen.reading and not has_kanji(chosen.reading):
            if chosen.deinflection_reasons and seg_text != chosen.expression:
                comp_reading = _inflected_reading(seg_text, chosen.expression, chosen.reading)
            else:
                comp_reading = chosen.reading
        else:
            comp_reading = seg_text

        comp_furigana = build_furigana(seg_text, comp_reading)
        summary = ""
        if chosen is not None:
            summary = "; ".join(chosen.glossary_text[:2])
            if len(summary) > 120:
                summary = summary[:117] + "..."
            dict_hit_notes.append(f"{seg_text}({len(reordered)}条@{chosen.dictionary})")

        components_added = False
        if not reordered and len(seg_text) >= 2 and has_kanji(seg_text):
            sub_dp = decompose_compound_fn(seg_text)
            if (
                len(sub_dp.components) >= 2
                and any(c.entries for c in sub_dp.components)
                and not has_kanji(sub_dp.suggested_reading)
            ):
                components.extend(sub_dp.components)
                logger.debug(
                    "[词典子拆分] %r (形态素整词无词典释义) -> %s",
                    seg_text,
                    " + ".join(f"{c.text}[{c.reading}]" for c in sub_dp.components),
                )
                for sc in sub_dp.components:
                    if sc.entries:
                        dict_hit_notes.append(
                            f"{sc.text}({len(sc.entries)}条@{sc.entries[0].dictionary})"
                        )
                components_added = True

        if not components_added:
            components.append(
                CompoundComponent(
                    text=seg_text,
                    reading=comp_reading,
                    furigana=comp_furigana,
                    summary=summary,
                    entries=reordered,
                )
            )

    res = build_compound_result(db, text, components)
    if dict_hit_notes:
        logger.debug("[词典关联] %s", ", ".join(dict_hit_notes))
    logger.debug(
        "[分词:%s+词典] %r -> %s | 读音=%r, 振假名=%r",
        tok.backend_name,
        text,
        " + ".join(f"{c.text}[{c.reading}]" for c in components),
        res.suggested_reading,
        res.suggested_furigana,
    )
    return res
