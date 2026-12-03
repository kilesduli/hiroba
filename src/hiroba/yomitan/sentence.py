"""Japanese/English sentence classification, token analysis, predicate merging, and furigana annotation."""

from __future__ import annotations

import re
from typing import Any, Callable

from hiroba.language import detect_language, is_english_sentence, tokenize_english_sentence
from hiroba.models import LookupResult, SentenceToken, strip_bold_tags
from hiroba.yomitan.furigana import build_furigana, has_kanji
from hiroba.yomitan.tokenizer import MorphTokenizer

_CONTENT_POS_SET = frozenset(
    {
        "名詞",
        "代名詞",
        "動詞",
        "形容詞",
        "形状詞",
        "副詞",
        "連体詞",
        "感動詞",
        "接続詞",
        "接頭詞",
        "接頭辞",
    }
)
_PUNCT_POS_SET = frozenset({"記号", "補助記号", "空白"})
_CLAUSE_PARTICLES = frozenset(
    {
        "は",
        "が",
        "を",
        "に",
        "へ",
        "で",
        "と",
        "から",
        "まで",
        "より",
        "も",
        "けど",
        "けれど",
        "けれども",
        "ので",
        "のに",
        "ば",
        "なら",
        "か",
        "ね",
        "よ",
        "わ",
    }
)
_SUBSIDIARY_VERBS = frozenset({"いる", "ある", "くる", "いく", "みる", "おく", "しまう", "おる"})
_PREDICATE_POS_SET = frozenset({"動詞", "形容詞", "形状詞"})
_INFLECTION_AUX_BASES = frozenset(
    {
        "ない",
        "た",
        "だ",
        "ます",
        "れる",
        "られる",
        "せる",
        "させる",
        "たい",
        "う",
        "よう",
        "ぬ",
        "ん",
        "ず",
        "まい",
        "らしい",
        "そう",
        "べし",
    }
)
_BOLD_SPLIT_RE = re.compile(r"(<b>.*?</b>)", re.IGNORECASE | re.DOTALL)
_SENTENCE_END_PUNCT = frozenset("。！？!?\n")
_SENTENCE_BREAKS = frozenset("\n\r。！？!?「」『』（）()")


def _join_furigana_parts(parts: list[str]) -> str:
    """Join component furigana strings using Anki's bracket furigana spacing rule."""
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        if "[" in part and out and not out[-1].endswith(" "):
            out.append(" ")
        out.append(part)
    return "".join(out)


def _is_sentence_heuristic_fallback(text: str) -> bool:
    """Fallback sentence detector when no morphological tokenizer is installed."""
    if not text:
        return False
    if any(ch in _SENTENCE_END_PUNCT for ch in text):
        return True
    if "、" in text and len(text) >= 6:
        return True
    if len(text) >= 12:
        return True
    if len(text) >= 7 and any(p in text[1:-1] for p in ("は", "が", "を", "に", "で", "と")):
        return True
    return False


def merge_japanese_predicate_chain(
    tokens: list[Any],
    start_idx: int = 0,
    *,
    spans: list[tuple[int, int]] | None = None,
    allow_na_adj_stem: bool = True,
    restrict_aux_bases: bool = False,
    include_subsidiary: bool = True,
) -> tuple[str, str, str, int] | None:
    """Merge a Japanese predicate token at ``start_idx`` with following auxiliaries/subsidiaries.

    Shared by head-predicate extraction, sentence classification, and sentence token merging.

    Returns ``(merged_surface, base_form, merged_reading, consumed_count)`` or ``None`` if
    ``tokens[start_idx]`` is not a predicate head.
    """
    n = len(tokens)
    if start_idx < 0 or start_idx >= n:
        return None

    first = tokens[start_idx]
    first_pos = getattr(first, "pos", "") or ""
    first_detail = getattr(first, "pos_detail", "") or ""
    is_pred = first_pos in _PREDICATE_POS_SET or (
        allow_na_adj_stem and first_pos == "名詞" and first_detail == "形容動詞語幹"
    )
    if not is_pred:
        return None

    base = getattr(first, "base_form", "") or first.surface
    if base == "*":
        base = first.surface
    surf_parts = [first.surface]
    read_parts = [first.reading or first.surface]
    last_end = spans[start_idx][1] if spans is not None else None
    i = start_idx + 1

    while i < n:
        if spans is not None and last_end is not None and spans[i][0] != last_end:
            break
        cur = tokens[i]
        cur_pos = getattr(cur, "pos", "") or ""
        cur_detail = getattr(cur, "pos_detail", "") or ""
        cur_base = getattr(cur, "base_form", "") or cur.surface
        if cur_base == "*":
            cur_base = cur.surface

        if cur_pos == "助動詞" and (not restrict_aux_bases or cur_base in _INFLECTION_AUX_BASES):
            surf_parts.append(cur.surface)
            read_parts.append(cur.reading or cur.surface)
            if spans is not None:
                last_end = spans[i][1]
            i += 1
            continue

        if cur_pos == "動詞" and (
            cur_detail == "接尾" or cur_base in ("れる", "られる", "せる", "させる")
        ):
            surf_parts.append(cur.surface)
            read_parts.append(cur.reading or cur.surface)
            if spans is not None:
                last_end = spans[i][1]
            i += 1
            continue

        if (
            include_subsidiary
            and cur_pos == "助詞"
            and cur.surface in ("て", "で")
            and i + 1 < n
            and (spans is None or spans[i + 1][0] == spans[i][1])
            and (getattr(tokens[i + 1], "base_form", "") or tokens[i + 1].surface)
            in _SUBSIDIARY_VERBS
        ):
            nxt = tokens[i + 1]
            surf_parts.append(cur.surface)
            read_parts.append(cur.reading or cur.surface)
            surf_parts.append(nxt.surface)
            read_parts.append(nxt.reading or nxt.surface)
            if spans is not None:
                last_end = spans[i + 1][1]
            i += 2
            continue

        break

    return "".join(surf_parts), base, "".join(read_parts), i - start_idx


def is_sentence(
    text: str,
    *,
    tokenizer: MorphTokenizer | None,
    has_single_dict_hit: Callable[[str], bool],
) -> bool:
    """Classify whether ``text`` is a sentence/clause (True) or a single word/phrase (False)."""
    cleaned = strip_bold_tags(text or "").strip()
    if not cleaned:
        return False

    if detect_language(cleaned) == "en":
        return is_english_sentence(cleaned)

    # Explicit sentence-ending punctuation or multiline text is always a sentence
    if any(ch in _SENTENCE_END_PUNCT for ch in cleaned):
        return True
    if "、" in cleaned and len(cleaned) >= 6:
        return True

    # Exact dictionary entries (e.g. idioms/proverbs like 十中八九) are words, not sentences
    try:
        if has_single_dict_hit(cleaned):
            return False
    except Exception:
        pass

    if tokenizer is not None and tokenizer.is_available:
        raw_tokens = tokenizer.tokenize(cleaned)
        non_punct = [
            t for t in raw_tokens if t.pos not in _PUNCT_POS_SET and t.surface.strip()
        ]
        if len(non_punct) <= 1:
            return False

        # Detect single conjugated verb/adj (+ trailing aux or て + subsidiary verb like 食べている)
        has_clause_particle = any(
            t.pos == "助詞" and t.surface in _CLAUSE_PARTICLES for t in non_punct
        )
        if not has_clause_particle:
            pred = merge_japanese_predicate_chain(
                non_punct,
                0,
                allow_na_adj_stem=False,
                restrict_aux_bases=False,
                include_subsidiary=True,
            )
            if pred is not None and pred[3] == len(non_punct):
                return False

        content_tokens = [t for t in non_punct if t.pos in _CONTENT_POS_SET]
        has_predicate = any(t.pos in _PREDICATE_POS_SET for t in non_punct) or any(
            t.pos == "助動詞" and t.base_form in ("です", "だ", "ます") for t in non_punct
        )

        # Clause particle connecting multiple segments -> sentence
        if has_clause_particle and len(content_tokens) >= 2:
            return True
        if has_clause_particle and has_predicate:
            return True
        # Multiple content words with a predicate (e.g. 昨日買った本 / すぐ行く)
        if len(content_tokens) >= 2 and has_predicate and len(cleaned) >= 5:
            return True
        # 3+ independent content words (e.g. long headline or clause without particles)
        if len(content_tokens) >= 3 and len(cleaned) >= 7:
            return True
        return False

    return _is_sentence_heuristic_fallback(cleaned)


def analyze_sentence_tokens(
    sentence: str,
    *,
    tokenizer: MorphTokenizer | None,
    decompose_compound_fn: Callable[[str], LookupResult],
) -> list[SentenceToken]:
    """Split a sentence into clickable SentenceToken chips with exact character spans."""
    plain = strip_bold_tags(sentence or "")
    if not plain.strip():
        return []

    if detect_language(plain) == "en":
        return tokenize_english_sentence(plain)

    if tokenizer is not None and tokenizer.is_available:
        raw_tokens = tokenizer.tokenize(plain)
        if raw_tokens:
            # Align every MorphToken to exact [start, end) offsets in ``plain``
            aligned_tokens: list[Any] = []
            spans: list[tuple[int, int]] = []
            cursor = 0
            for mt in raw_tokens:
                surf = mt.surface
                if not surf:
                    continue
                idx = plain.find(surf, cursor)
                if idx == -1:
                    idx = cursor
                start = idx
                end = min(len(plain), start + len(surf))
                cursor = end
                aligned_tokens.append(mt)
                spans.append((start, end))

            # Merge predicate (動詞/形容詞/形状詞) + immediately following inflection auxiliaries
            # (e.g. 来 + ない -> 来ない [lemma=来る], 買っ + た -> 買った [lemma=買う])
            merged: list[SentenceToken] = []
            i = 0
            while i < len(aligned_tokens):
                mt = aligned_tokens[i]
                start, end = spans[i]
                pos = mt.pos or ""
                pred = merge_japanese_predicate_chain(
                    aligned_tokens,
                    i,
                    spans=spans,
                    allow_na_adj_stem=False,
                    restrict_aux_bases=True,
                    include_subsidiary=False,
                )
                if pred is not None:
                    _pred_surf, base, reading, count = pred
                    end = spans[i + count - 1][1]
                    surf = plain[start:end]
                    i += count
                else:
                    surf = plain[start:end]
                    base = mt.base_form if (mt.base_form and mt.base_form != "*") else surf
                    reading = mt.reading or surf
                    i += 1

                is_punct = (pos in _PUNCT_POS_SET) or (not surf.strip()) or all(
                    ch in _SENTENCE_BREAKS or ch.isspace() for ch in surf
                )
                is_content = (pos in _CONTENT_POS_SET) and not is_punct
                merged.append(
                    SentenceToken(
                        surface=surf,
                        base_form=base,
                        reading=reading,
                        pos=pos,
                        start=start,
                        end=end,
                        is_content_word=is_content,
                        is_punctuation=is_punct,
                    )
                )
            return merged

    # Fallback when no morphological tokenizer is installed: use dictionary DP components
    dp_res = decompose_compound_fn(plain)
    fallback_tokens: list[SentenceToken] = []
    cursor = 0
    for comp in dp_res.components:
        surf = comp.text
        if not surf:
            continue
        idx = plain.find(surf, cursor)
        if idx == -1:
            idx = cursor
        start = idx
        end = min(len(plain), start + len(surf))
        cursor = end
        is_punct = (not surf.strip()) or all(ch in _SENTENCE_BREAKS or ch.isspace() for ch in surf)
        base = comp.entries[0].expression if comp.entries else surf
        is_content = (not is_punct) and (has_kanji(surf) or len(surf) >= 2 or bool(comp.entries))
        fallback_tokens.append(
            SentenceToken(
                surface=surf,
                base_form=base,
                reading=comp.reading or surf,
                pos="",
                start=start,
                end=end,
                is_content_word=is_content,
                is_punctuation=is_punct,
            )
        )
    return fallback_tokens


def annotate_plain_furigana(
    plain: str,
    *,
    tokenizer: MorphTokenizer | None,
    decompose_with_tokenizer_fn: Callable[[str, MorphTokenizer, list[Any] | None], LookupResult | None],
    decompose_compound_fn: Callable[[str], LookupResult],
) -> str:
    """Return Anki bracket furigana for a plain Japanese string, preserving whitespace gaps."""
    if not plain or not has_kanji(plain):
        return plain
    if tokenizer is not None and tokenizer.is_available:
        morph_tokens = tokenizer.tokenize(plain)
        if morph_tokens:
            parts: list[str] = []
            pos = 0
            all_resolved = True
            for mt in morph_tokens:
                surf = mt.surface
                if not surf:
                    continue
                idx = plain.find(surf, pos)
                if idx == -1:
                    all_resolved = False
                    break
                if idx > pos:
                    gap = plain[pos:idx]
                    if not gap.isspace():
                        all_resolved = False
                        break
                    parts.append(gap)
                pos = idx + len(surf)
                if not has_kanji(surf):
                    parts.append(surf)
                elif mt.reading and not has_kanji(mt.reading):
                    parts.append(build_furigana(surf, mt.reading))
                else:
                    all_resolved = False
                    break
            if all_resolved and pos < len(plain):
                trailing = plain[pos:]
                if trailing.isspace():
                    parts.append(trailing)
                    pos = len(plain)
                else:
                    all_resolved = False
            if all_resolved and pos == len(plain):
                return _join_furigana_parts(parts)
        res = decompose_with_tokenizer_fn(plain, tokenizer, morph_tokens or None)
        if res is not None and res.suggested_furigana:
            return res.suggested_furigana
    res = decompose_compound_fn(plain)
    return res.suggested_furigana or plain


def annotate_sentence_furigana(
    sentence: str,
    *,
    tokenizer: MorphTokenizer | None,
    decompose_with_tokenizer_fn: Callable[[str, MorphTokenizer, list[Any] | None], LookupResult | None],
    decompose_compound_fn: Callable[[str], LookupResult],
) -> str:
    """Return Anki bracket furigana for a sentence, preserving ``<b>...</b>`` highlights and spaces."""
    cleaned = (sentence or "").strip()
    if not cleaned or not has_kanji(cleaned):
        return cleaned
    if "<b>" not in cleaned.lower():
        return annotate_plain_furigana(
            cleaned,
            tokenizer=tokenizer,
            decompose_with_tokenizer_fn=decompose_with_tokenizer_fn,
            decompose_compound_fn=decompose_compound_fn,
        )

    # Parse bold spans from the intact sentence so MeCab/Sudachi keeps full context
    # across <b>...</b> boundaries without splitting words or querying full glossaries.
    plain_chunks: list[str] = []
    bold_spans: list[tuple[int, int]] = []
    cursor = 0
    for chunk in _BOLD_SPLIT_RE.split(cleaned):
        if not chunk:
            continue
        low = chunk.lower()
        if low.startswith("<b>") and low.endswith("</b>"):
            inner = chunk[3:-4]
            plain_chunks.append(inner)
            bold_spans.append((cursor, cursor + len(inner)))
            cursor += len(inner)
        else:
            plain_chunks.append(chunk)
            cursor += len(chunk)
    plain = "".join(plain_chunks)

    if tokenizer is not None and tokenizer.is_available and bold_spans:
        morph_tokens = tokenizer.tokenize(plain)
        if morph_tokens:
            span_starts = {s for s, _e in bold_spans}
            span_ends = {e for _s, e in bold_spans}
            all_bounds = span_starts | span_ends
            pos = 0
            out_segments: list[tuple[bool, list[str]]] = []
            in_bold = False
            cur_parts: list[str] = []
            aligned = True

            def _emit_gap(gap_start: int, gap_end: int) -> None:
                nonlocal in_bold, cur_parts
                cur = gap_start
                while cur < gap_end:
                    if not in_bold and cur in span_starts:
                        if cur_parts:
                            out_segments.append((False, cur_parts))
                            cur_parts = []
                        in_bold = True
                    next_b = min((b for b in all_bounds if cur < b <= gap_end), default=gap_end)
                    cur_parts.append(plain[cur:next_b])
                    cur = next_b
                    if in_bold and cur in span_ends:
                        out_segments.append((True, cur_parts))
                        cur_parts = []
                        in_bold = False

            for mt in morph_tokens:
                surf = mt.surface
                if not surf:
                    continue
                idx = plain.find(surf, pos)
                if idx == -1:
                    aligned = False
                    break
                if idx > pos:
                    gap = plain[pos:idx]
                    if not gap.isspace():
                        aligned = False
                        break
                    _emit_gap(pos, idx)
                t_start = idx
                t_end = idx + len(surf)
                pos = t_end
                if not in_bold and t_start in span_starts:
                    if cur_parts:
                        out_segments.append((False, cur_parts))
                        cur_parts = []
                    in_bold = True
                # Reject if a bold boundary falls strictly inside a token
                if any(t_start < b < t_end for b in all_bounds):
                    aligned = False
                    break
                if not has_kanji(surf):
                    cur_parts.append(surf)
                elif mt.reading and not has_kanji(mt.reading):
                    cur_parts.append(build_furigana(surf, mt.reading))
                else:
                    aligned = False
                    break
                if in_bold and t_end in span_ends:
                    out_segments.append((True, cur_parts))
                    cur_parts = []
                    in_bold = False

            if aligned and pos < len(plain):
                trailing = plain[pos:]
                if trailing.isspace():
                    _emit_gap(pos, len(plain))
                    pos = len(plain)
                else:
                    aligned = False

            if aligned and pos == len(plain) and not in_bold:
                if cur_parts:
                    out_segments.append((False, cur_parts))
                rendered: list[str] = []
                for is_b, seg_parts in out_segments:
                    text_seg = _join_furigana_parts(seg_parts)
                    rendered.append(f"<b>{text_seg}</b>" if is_b else text_seg)
                return "".join(rendered)

    parts_fallback: list[str] = []
    for chunk in _BOLD_SPLIT_RE.split(cleaned):
        if not chunk:
            continue
        low = chunk.lower()
        if low.startswith("<b>") and low.endswith("</b>"):
            inner = chunk[3:-4]
            annotated_inner = annotate_plain_furigana(
                inner,
                tokenizer=tokenizer,
                decompose_with_tokenizer_fn=decompose_with_tokenizer_fn,
                decompose_compound_fn=decompose_compound_fn,
            )
            parts_fallback.append(f"<b>{annotated_inner}</b>")
        else:
            parts_fallback.append(
                annotate_plain_furigana(
                    chunk,
                    tokenizer=tokenizer,
                    decompose_with_tokenizer_fn=decompose_with_tokenizer_fn,
                    decompose_compound_fn=decompose_compound_fn,
                )
            )
    return "".join(parts_fallback)
