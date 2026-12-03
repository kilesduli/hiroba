"""Yomitan dictionary lookup engine with Japanese deinflection and compound decomposition."""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
import re
import threading
from typing import Any

from hiroba.models import (
    CompoundComponent,
    LookupResult,
    SentenceToken,
    TermEntry,
    strip_bold_tags,
)

logger = logging.getLogger(__name__)
from hiroba.yomitan.database import DictionaryDatabase
from hiroba.yomitan.deinflector import DeinflectionCandidate, deinflect, rules_match
from hiroba.yomitan.furigana import (
    build_furigana,
    has_kanji,
    is_kana,
    is_kanji_char,
    is_katakana_char,
    katakana_to_hiragana,
)
from hiroba.yomitan.structured_content import render_glossary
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


_MAX_SCAN_LEN = 24
_MAX_COMPOUND_SPAN = 16
_SENTENCE_BREAKS = frozenset("\n\r。！？!?「」『』（）()")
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

_HOVER_EXTEND_SUFFIXES = frozenset({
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
})


def _split_tags(raw: str) -> list[str]:
    return [t for t in raw.split() if t] if raw else []


def _row_dedup_key(row: dict[str, Any]) -> tuple[Any, ...]:
    if "mdx_glossary_html" in row or "mdx_glossary_text" in row:
        content = str(row.get("mdx_glossary_html") or "") or "\n".join(
            str(x) for x in row.get("mdx_glossary_text", ())
        )
    else:
        content = str(row.get("glossary_json", ""))
    return (
        row["dict_id"],
        row["expression"],
        row["reading"],
        row["sequence"],
        content,
    )


def _row_to_term_entry(
    row: dict[str, Any],
    matched_text: str,
    reasons: list[str],
) -> TermEntry:
    if "mdx_glossary_html" in row or "mdx_glossary_text" in row:
        glossary_text = [
            str(x) for x in row.get("mdx_glossary_text", []) if str(x).strip()
        ]
        glossary_html = str(row.get("mdx_glossary_html", ""))
    else:
        try:
            raw_glossary = json.loads(row["glossary_json"])
        except Exception:
            raw_glossary = []
        if not isinstance(raw_glossary, list):
            raw_glossary = [raw_glossary]

        if (
            len(raw_glossary) == 1
            and isinstance(raw_glossary[0], dict)
            and raw_glossary[0].get("type") == "mdx-html"
        ):
            glossary_text = [str(x) for x in raw_glossary[0].get("text", []) if str(x).strip()]
            glossary_html = str(raw_glossary[0].get("html", ""))
        else:
            glossary_text, glossary_html = render_glossary(raw_glossary)
    return TermEntry(
        expression=str(row["expression"]),
        reading=str(row["reading"]),
        dictionary=str(row["dict_title"]),
        glossary_text=glossary_text,
        glossary_html=glossary_html,
        definition_tags=_split_tags(str(row["definition_tags"] or "")),
        term_tags=_split_tags(str(row["term_tags"] or "")),
        rules=_split_tags(str(row["rules"] or "")),
        score=int(row["score"] or 0),
        sequence=int(row["sequence"] or 0),
        matched_text=matched_text,
        deinflection_reasons=list(reasons),
    )


def _inflected_reading(surface: str, base_expr: str, base_reading: str) -> str:
    """Derive the reading of an inflected surface form from its dictionary form."""
    if not base_reading:
        return surface
    if surface == base_expr:
        return base_reading

    # Find common prefix between surface and dictionary expression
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


def _is_all_kanji(text: str) -> bool:
    return bool(text) and all(is_kanji_char(c) for c in text)


def _is_katakana_word(text: str) -> bool:
    return bool(text) and all(is_katakana_char(c) or c == "ー" for c in text)


_EN_PHRASE_PLACEHOLDERS = frozenset(
    {"something", "somebody", "sb", "sth", "oneself", "one"}
)


def _english_phrase_entry_matches_candidates(
    entry_expression: str,
    candidate_terms: list[str],
) -> bool:
    """Return True if a multi-word English dictionary headword genuinely matches a candidate.

    Prevents MDX ``@@@LINK=`` redirects to longer idioms with extra leading words (e.g.
    hovering ``real things`` -> ``real thing`` redirecting to ``the real thing``) from
    hijacking normal word hover lookups, while still matching genuine phrases like
    ``take off`` / ``take-off``, ``high school`` / ``high-school``, and ``in terms of something``.
    """
    cand_token_sets = [
        tuple(re.findall(r"[a-z]+", c.lower()))
        for c in candidate_terms
        if c
    ]
    cand_token_sets = [t for t in cand_token_sets if t]
    if not cand_token_sets:
        return False

    # Entries may list pipe-separated variants like "in terms of something | in… terms"
    variants = [v.strip() for v in (entry_expression or "").split("|") if v.strip()]
    for variant in variants:
        tokens = tuple(re.findall(r"[a-z]+", variant.lower()))
        if not tokens:
            continue
        if tokens in cand_token_sets:
            return True
        # Allow trailing dictionary placeholders like "something" / "somebody" (e.g. "in terms of something")
        trimmed = list(tokens)
        while len(trimmed) > 1 and trimmed[-1] in _EN_PHRASE_PLACEHOLDERS:
            trimmed.pop()
        if tuple(trimmed) in cand_token_sets:
            return True
    return False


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


class YomitanLookupEngine:
    """High-level Japanese lookup engine combining MeCab/Sudachi with Yomitan & MDX dictionaries."""

    def __init__(
        self,
        db: DictionaryDatabase,
        tokenizer: MorphTokenizer | None = None,
        use_morphological: bool = True,
    ) -> None:
        self.db = db
        self.use_morphological = bool(use_morphological)
        self._tokenizer: MorphTokenizer | None = tokenizer
        self._tokenizer_checked: bool = tokenizer is not None
        self._tokenizer_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._lookup_cache: OrderedDict[tuple[Any, ...], LookupResult] = OrderedDict()

    def clear_cache(self) -> None:
        """Clear cached lookup results."""
        with self._cache_lock:
            self._lookup_cache.clear()

    @property
    def tokenizer(self) -> MorphTokenizer | None:
        if not self.use_morphological:
            return None
        if not self._tokenizer_checked:
            with self._tokenizer_lock:
                if not self._tokenizer_checked:
                    self._tokenizer = MorphTokenizer()
                    self._tokenizer_checked = True
                    if self._tokenizer.is_available:
                        logger.debug("[形态素] 已启用外部日语分词引擎: %s", self._tokenizer.backend_name)
        return self._tokenizer

    def lookup(
        self,
        text: str,
        max_results: int = 20,
        *,
        sentence: str = "",
    ) -> LookupResult:
        """Look up a Japanese or English word, inflected form, compound word, or sentence."""
        query = text.strip()
        if not query:
            return LookupResult(query=text)

        sent_clean = (sentence or "").strip()
        db_ver = getattr(self.db, "mutation_version", None)
        cache_key: tuple[Any, ...] | None = None
        if db_ver is not None:
            cache_key = (int(db_ver), bool(self.use_morphological), query, int(max_results), sent_clean)
            with self._cache_lock:
                cached = self._lookup_cache.get(cache_key)
                if cached is not None:
                    self._lookup_cache.move_to_end(cache_key)
                    return cached

        res = self._lookup_uncached(query, max_results=max_results, sentence=sent_clean)
        if cache_key is not None:
            with self._cache_lock:
                self._lookup_cache[cache_key] = res
                if len(self._lookup_cache) > 256:
                    self._lookup_cache.popitem(last=False)
        return res

    def _lookup_uncached(
        self,
        query: str,
        max_results: int = 20,
        *,
        sentence: str = "",
    ) -> LookupResult:
        from hiroba.english_pos import lemmatize_english_with_nlp
        from hiroba.language import (
            detect_language,
            extract_english_ipa_from_text,
        )

        logger.debug("[查词] 开始查询: %r", query)

        # English lookup path: NLP lemmatization first (spaCy -> NLTK WordNet -> builtin rules)
        if detect_language(query) == "en":
            cand_terms = lemmatize_english_with_nlp(query, sentence=sentence)
            expr_rows = self.db.find_terms_by_expressions(cand_terms, language="en")
            expr_index, _kana_index = self._index_rows(expr_rows, [])
            en_entries = self._resolve_english_candidates(
                query, cand_terms, expr_index, max_results=max_results
            )
            if en_entries:
                ipa = ""
                for entry in en_entries:
                    if entry.reading:
                        ipa = entry.reading
                        break
                    ipa = extract_english_ipa_from_text(entry.glossary_text)
                    if ipa:
                        entry.reading = ipa
                        break
                logger.debug(
                    "[查词:EN] 命中 %r: %d 条 (IPA=%r @ %s)",
                    query,
                    len(en_entries),
                    ipa,
                    en_entries[0].dictionary,
                )
                return LookupResult(
                    query=query,
                    exact_entries=en_entries,
                    components=[],
                    suggested_reading=ipa,
                    suggested_furigana="",
                    pitches=[],
                    frequencies=[],
                    is_compound_fallback=False,
                )
            logger.debug("[查词:EN] %r 未在本地词典命中", query)
            return LookupResult(query=query)

        # Japanese lookup path:
        # Stage 1: Direct exact dictionary headword check (zero brute-force deinflection;
        #          preserves whole-word dictionary entries like お兄さん / 十中八九 / 中国人)
        direct_entries = self._lookup_exact_japanese(query, max_results=max_results)
        if direct_entries:
            res = self._build_exact_result(query, direct_entries)
            logger.debug(
                "[查词] 精确命中 %r: %d 条 (首选: %s [%s] @ %s)",
                query,
                len(direct_entries),
                direct_entries[0].expression,
                res.suggested_reading,
                direct_entries[0].dictionary,
            )
            return res

        # Stage 2: MeCab / Sudachi morphological analysis FIRST (conjugation lemma + compound)
        tok = self.tokenizer
        if tok is not None and tok.is_available:
            raw_tokens = tok.tokenize(query)
            if raw_tokens:
                pred = self._extract_mecab_head_predicate(raw_tokens)
                if pred is not None and pred[3] == len(raw_tokens):
                    _pred_surf, base_form, _pred_read, _cnt = pred
                    if base_form and base_form != query:
                        lemma_entries = self._lookup_exact_japanese(
                            base_form,
                            matched_text=query,
                            reasons=[raw_tokens[0].pos or "原形"],
                            preferred_reading=raw_tokens[0].reading,
                            max_results=max_results,
                        )
                        if lemma_entries:
                            res = self._build_exact_result(query, lemma_entries)
                            logger.debug(
                                "[查词:%s] 活用还原 %r -> %r (%d 条)",
                                tok.backend_name,
                                query,
                                base_form,
                                len(lemma_entries),
                            )
                            return res

                logger.debug("[查词] %r 无精确命中，进入「%s + 词典」联合分词", query, tok.backend_name)
                hybrid_res = self._decompose_with_tokenizer(query, tok)
                if hybrid_res is not None:
                    return hybrid_res

        # Stage 3: Built-in deinflection & dictionary DP fallback (when MeCab unavailable or missed)
        exact_entries = self._lookup_single(query, max_results=max_results)
        if exact_entries:
            res = self._build_exact_result(query, exact_entries)
            logger.debug(
                "[查词:回退] 反推命中 %r: %d 条 (首选: %s [%s] @ %s)",
                query,
                len(exact_entries),
                exact_entries[0].expression,
                res.suggested_reading,
                exact_entries[0].dictionary,
            )
            return res

        logger.debug("[查词] %r 无精确命中，进入词典 DP 切分", query)
        return self._decompose_compound(query)

    def is_sentence(self, text: str) -> bool:
        """Classify whether ``text`` is a sentence/clause (True) or a single word/phrase (False)."""
        cleaned = strip_bold_tags(text or "").strip()
        if not cleaned:
            return False

        from hiroba.language import detect_language, is_english_sentence

        if detect_language(cleaned) == "en":
            return is_english_sentence(cleaned)

        # Explicit sentence-ending punctuation or multiline text is always a sentence
        if any(ch in _SENTENCE_END_PUNCT for ch in cleaned):
            return True
        if "、" in cleaned and len(cleaned) >= 6:
            return True

        # Exact dictionary entries (e.g. idioms/proverbs like 十中八九) are words, not sentences
        try:
            if self._lookup_single(cleaned, max_results=1):
                return False
        except Exception:
            pass

        tok = self.tokenizer
        if tok is not None and tok.is_available:
            raw_tokens = tok.tokenize(cleaned)
            non_punct = [
                t for t in raw_tokens if t.pos not in _PUNCT_POS_SET and t.surface.strip()
            ]
            if len(non_punct) <= 1:
                return False

            # Detect single conjugated verb/adj (+ trailing aux or て + subsidiary verb like 食べている)
            first_pos = non_punct[0].pos
            has_clause_particle = any(
                t.pos == "助詞" and t.surface in _CLAUSE_PARTICLES for t in non_punct
            )
            if first_pos in _PREDICATE_POS_SET and not has_clause_particle:
                if all(t.pos == "助動詞" for t in non_punct[1:]):
                    return False
                if (
                    len(non_punct) >= 3
                    and non_punct[1].surface in ("て", "で")
                    and non_punct[2].base_form in _SUBSIDIARY_VERBS
                    and all(t.pos in ("助動詞", "助詞") for t in non_punct[3:])
                ):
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

    def analyze_sentence_tokens(self, sentence: str) -> list[SentenceToken]:
        """Split a sentence into clickable SentenceToken chips with exact character spans."""
        plain = strip_bold_tags(sentence or "")
        if not plain.strip():
            return []

        from hiroba.language import detect_language, tokenize_english_sentence

        if detect_language(plain) == "en":
            return tokenize_english_sentence(plain)

        tok = self.tokenizer
        if tok is not None and tok.is_available:
            raw_tokens = tok.tokenize(plain)
            if raw_tokens:
                # Align every MorphToken to exact [start, end) offsets in ``plain``
                positioned: list[tuple[Any, int, int]] = []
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
                    positioned.append((mt, start, end))

                # Merge predicate (動詞/形容詞/形状詞) + immediately following inflection auxiliaries
                # (e.g. 来 + ない -> 来ない [lemma=来る], 買っ + た -> 買った [lemma=買う])
                merged: list[SentenceToken] = []
                i = 0
                while i < len(positioned):
                    mt, start, end = positioned[i]
                    surf = plain[start:end]
                    pos = mt.pos or ""
                    base = mt.base_form if (mt.base_form and mt.base_form != "*") else surf
                    reading = mt.reading or surf

                    if pos in _PREDICATE_POS_SET:
                        j = i + 1
                        while j < len(positioned):
                            nxt, n_start, n_end = positioned[j]
                            if n_start != end:
                                break
                            nxt_base = nxt.base_form if (nxt.base_form and nxt.base_form != "*") else nxt.surface
                            is_aux_verb = (
                                nxt.pos == "助動詞" and nxt_base in _INFLECTION_AUX_BASES
                            ) or (
                                nxt.pos == "動詞"
                                and (
                                    getattr(nxt, "pos_detail", "") == "接尾"
                                    or nxt_base in ("れる", "られる", "せる", "させる")
                                )
                            )
                            if is_aux_verb:
                                end = n_end
                                reading += nxt.reading or nxt.surface
                                j += 1
                            else:
                                break
                        surf = plain[start:end]
                        i = j
                    else:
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
        dp_res = self._decompose_compound(plain)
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

    def _annotate_plain_furigana(self, plain: str) -> str:
        if not plain or not has_kanji(plain):
            return plain
        tok = self.tokenizer
        if tok is not None and tok.is_available:
            morph_tokens = tok.tokenize(plain)
            if morph_tokens:
                parts: list[str] = []
                all_resolved = True
                for mt in morph_tokens:
                    surf = mt.surface
                    if not has_kanji(surf):
                        parts.append(surf)
                    elif mt.reading and not has_kanji(mt.reading):
                        parts.append(build_furigana(surf, mt.reading))
                    else:
                        all_resolved = False
                        break
                if all_resolved:
                    return _join_furigana_parts(parts)
            res = self._decompose_with_tokenizer(plain, tok)
            if res is not None and res.suggested_furigana:
                return res.suggested_furigana
        res = self._decompose_compound(plain)
        return res.suggested_furigana or plain

    def annotate_sentence_furigana(self, sentence: str) -> str:
        """Return Anki bracket furigana for a sentence, preserving ``<b>...</b>`` target highlights."""
        cleaned = (sentence or "").strip()
        if not cleaned or not has_kanji(cleaned):
            return cleaned
        if "<b>" not in cleaned.lower():
            return self._annotate_plain_furigana(cleaned)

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

        tok = self.tokenizer
        if tok is not None and tok.is_available and bold_spans:
            morph_tokens = tok.tokenize(plain)
            if morph_tokens:
                # Verify token boundaries align with bold spans and all kanji tokens have readings
                span_starts = {s for s, _e in bold_spans}
                span_ends = {e for _s, e in bold_spans}
                pos = 0
                out_segments: list[tuple[bool, list[str]]] = []
                in_bold = False
                cur_parts: list[str] = []
                aligned = True
                for mt in morph_tokens:
                    surf = mt.surface
                    t_start = pos
                    t_end = pos + len(surf)
                    pos = t_end
                    if not in_bold and t_start in span_starts:
                        if cur_parts:
                            out_segments.append((False, cur_parts))
                            cur_parts = []
                        in_bold = True
                    # Reject if a bold boundary falls strictly inside a token
                    if any(t_start < b < t_end for b in span_starts | span_ends):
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
                annotated_inner = self._annotate_plain_furigana(inner)
                parts_fallback.append(f"<b>{annotated_inner}</b>")
            else:
                parts_fallback.append(self._annotate_plain_furigana(chunk))
        return "".join(parts_fallback)

    def lookup_sentence_prefix(self, sentence: str, offset: int = 0) -> LookupResult:
        """Look up the longest matching Japanese or English word/phrase starting at sentence[offset:]."""
        if not sentence or offset < 0 or offset >= len(sentence):
            return LookupResult(query="")

        from hiroba.english_pos import lemmatize_english_with_nlp
        from hiroba.language import detect_language, extract_english_ipa_from_text, lemmatize_english_candidates

        raw_tail = sentence[offset : offset + max(_MAX_SCAN_LEN, 48)]
        if detect_language(raw_tail) == "en":
            # Extract up to 3 leading English words (e.g. "take off", "in terms of", "wooden")
            word_matches = list(re.finditer(r"[A-Za-z]+(?:['’-][A-Za-z]+)*", raw_tail))
            if not word_matches:
                return LookupResult(query="")
            # Build phrase candidates from 3 words -> 2 words -> 1 word (preserving exact text)
            first_start = word_matches[0].start()
            phrase_spans: list[str] = []
            max_words = min(3, len(word_matches))
            for wc in range(max_words, 0, -1):
                span_txt = raw_tail[first_start : word_matches[wc - 1].end()].strip()
                if span_txt and not any(ch in ".!?;,\n" for ch in span_txt):
                    phrase_spans.append(span_txt)
            if not phrase_spans:
                phrase_spans = [word_matches[0].group(0)]

            all_exprs: list[str] = []
            span_cand_terms: dict[str, list[str]] = {}
            for sp in phrase_spans:
                c_terms = (
                    lemmatize_english_candidates(sp)
                    if " " in sp
                    else lemmatize_english_with_nlp(sp, sentence=sentence)
                )
                span_cand_terms[sp] = c_terms
                all_exprs.extend(c_terms)

            expr_rows = self.db.find_terms_by_expressions(all_exprs, language="en")
            expr_index, _kana_index = self._index_rows(expr_rows, [])
            for sp in phrase_spans:
                entries = self._resolve_english_candidates(
                    sp, span_cand_terms[sp], expr_index, max_results=20
                )
                # For multi-word prefix spans (e.g. "real things"), reject MDX @@@LINK redirects
                # to different/longer idioms like "the real thing" that weren't in the text.
                if entries and " " in sp:
                    cand_terms = span_cand_terms[sp]
                    entries = [
                        e
                        for e in entries
                        if _english_phrase_entry_matches_candidates(e.expression, cand_terms)
                    ]
                if entries:
                    ipa = ""
                    for entry in entries:
                        if entry.reading:
                            ipa = entry.reading
                            break
                        ipa = extract_english_ipa_from_text(entry.glossary_text)
                        if ipa:
                            entry.reading = ipa
                            break
                    return LookupResult(
                        query=sp,
                        exact_entries=entries,
                        components=[],
                        suggested_reading=ipa,
                        suggested_furigana="",
                        pitches=[],
                        frequencies=[],
                        is_compound_fallback=False,
                    )
            return LookupResult(query=phrase_spans[-1])

        raw_tail = sentence[offset : offset + _MAX_SCAN_LEN]
        # Stop at sentence-ending punctuation after the first character
        end_idx = len(raw_tail)
        for i in range(1, len(raw_tail)):
            if raw_tail[i] in _SENTENCE_BREAKS:
                end_idx = i
                break
        tail = raw_tail[:end_idx].strip()
        if not tail:
            return LookupResult(query="")

        # Stage 1: MeCab / Sudachi morphological prefix analysis FIRST
        tok = self.tokenizer
        if tok is not None and tok.is_available:
            mecab_res = self._lookup_japanese_prefix_with_mecab(tail, tok)
            if mecab_res is not None:
                return mecab_res

        # Stage 2: Built-in prefix + deinflection fallback (when MeCab unavailable or missed)
        prefix_candidates: dict[int, list[DeinflectionCandidate]] = {}
        all_exprs: list[str] = []
        all_kana: list[str] = []

        for length in range(len(tail), 0, -1):
            sub = tail[:length]
            cands = deinflect(sub)
            prefix_candidates[length] = cands
            for c in cands:
                all_exprs.append(c.term)
                if is_kana(c.term):
                    all_kana.append(katakana_to_hiragana(c.term, keep_prolonged=False))

        expr_rows = self.db.find_terms_by_expressions(all_exprs, language="ja")
        kana_rows = self.db.find_terms_by_readings(all_kana, language="ja")
        expr_index, kana_index = self._index_rows(expr_rows, kana_rows)

        for length in range(len(tail), 0, -1):
            sub = tail[:length]
            entries = self._resolve_candidates(
                sub,
                prefix_candidates[length],
                expr_index,
                kana_index,
                max_results=20,
            )
            if not entries:
                continue

            # If we matched a multi-kanji noun prefix (e.g., 中国 in 中国人です)
            # immediately followed by a productive suffix kanji (e.g., 人) in the
            # dictionary, return the compound decomposition for 中国人!
            if (
                length >= 2
                and length < len(tail)
                and _is_all_kanji(sub)
                and tail[length] in _HOVER_EXTEND_SUFFIXES
            ):
                next_kanji = tail[length]
                if self.db.find_terms_by_expressions([next_kanji], language="ja"):
                    compound_res = self._decompose_compound(tail[: length + 1])
                    if (
                        compound_res.is_compound_fallback
                        and len(compound_res.components) >= 2
                        and all(c.entries for c in compound_res.components)
                    ):
                        return compound_res

            return self._build_exact_result(sub, entries)

        return LookupResult(query=tail[:1])

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _index_rows(
        expr_rows: list[dict[str, Any]],
        kana_rows: list[dict[str, Any]],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        expr_index: dict[str, list[dict[str, Any]]] = {}
        for r in expr_rows:
            expr_key = str(r["expression"])
            expr_index.setdefault(expr_key, []).append(r)
            mq = str(r.get("matched_query") or "")
            if mq and mq != expr_key:
                expr_index.setdefault(mq, []).append(r)

        kana_index: dict[str, list[dict[str, Any]]] = {}
        for r in kana_rows:
            read_src = str(r["reading"]) or str(r["expression"])
            r_hira = katakana_to_hiragana(read_src, keep_prolonged=False)
            e_hira = katakana_to_hiragana(str(r["expression"]), keep_prolonged=False)
            kana_index.setdefault(r_hira, []).append(r)
            if e_hira != r_hira:
                kana_index.setdefault(e_hira, []).append(r)
        return expr_index, kana_index

    def _lookup_single(self, query: str, max_results: int = 20) -> list[TermEntry]:
        cands = deinflect(query)
        all_exprs = [c.term for c in cands]
        all_kana = [
            katakana_to_hiragana(c.term, keep_prolonged=False)
            for c in cands
            if is_kana(c.term)
        ]

        expr_rows = self.db.find_terms_by_expressions(all_exprs, language="ja")
        kana_rows = self.db.find_terms_by_readings(all_kana, language="ja")
        expr_index, kana_index = self._index_rows(expr_rows, kana_rows)

        return self._resolve_candidates(
            query, cands, expr_index, kana_index, max_results=max_results
        )

    def _resolve_candidates(
        self,
        surface: str,
        candidates: list[DeinflectionCandidate],
        expr_index: dict[str, list[dict[str, Any]]],
        kana_index: dict[str, list[dict[str, Any]]],
        max_results: int = 20,
    ) -> list[TermEntry]:
        ranked: list[tuple[tuple[int, int, int, int, int, int], dict[str, Any], list[str]]] = []
        seen_row_keys: set[tuple[Any, ...]] = set()

        for cand in candidates:
            is_orig = len(cand.reasons) == 0
            reason_len = len(cand.reasons)

            # 1) Expression matches
            for row in expr_index.get(cand.term, ()):
                row_rules = _split_tags(str(row["rules"] or ""))
                row_def_tags = _split_tags(str(row["definition_tags"] or ""))
                if not is_orig and not rules_match(cand.rules, row_rules, row_def_tags):
                    continue
                dedup = _row_dedup_key(row)
                if dedup in seen_row_keys:
                    continue
                seen_row_keys.add(dedup)
                tier = 0 if is_orig else 2
                sort_key = (
                    tier,
                    reason_len,
                    int(row["dict_priority"]),
                    -int(row["score"]),
                    int(row["sequence"]),
                    int(row["id"]),
                )
                ranked.append((sort_key, row, cand.reasons))

            # 2) Kana reading / normalized expression matches
            if is_kana(cand.term):
                hira = katakana_to_hiragana(cand.term, keep_prolonged=False)
                for row in kana_index.get(hira, ()):
                    row_rules = _split_tags(str(row["rules"] or ""))
                    row_def_tags = _split_tags(str(row["definition_tags"] or ""))
                    if not is_orig and not rules_match(cand.rules, row_rules, row_def_tags):
                        continue
                    dedup = _row_dedup_key(row)
                    if dedup in seen_row_keys:
                        continue
                    seen_row_keys.add(dedup)
                    tier = 1 if is_orig else 3
                    sort_key = (
                        tier,
                        reason_len,
                        int(row["dict_priority"]),
                        -int(row["score"]),
                        int(row["sequence"]),
                        int(row["id"]),
                    )
                    ranked.append((sort_key, row, cand.reasons))

        ranked.sort(key=lambda item: item[0])
        return [
            _row_to_term_entry(row, matched_text=surface, reasons=reasons)
            for _, row, reasons in ranked[:max_results]
        ]

    @staticmethod
    def _extract_mecab_head_predicate(
        raw_tokens: list[Any],
    ) -> tuple[str, str, str, int] | None:
        """Merge a leading Japanese predicate + inflection/subsidiary chain from MeCab tokens.

        Examples:
        - 食べ + させ + られ + た -> ("食べさせられた", "食べる", "たべさせられた", 4)
        - 食べ + て + い + た     -> ("食べていた", "食べる", "たべていた", 4)
        - 行か + なかっ + た       -> ("行かなかった", "行く", "いかなかった", 3)
        - 綺麗 + だっ + た         -> ("綺麗だった", "綺麗", "きれいだった", 3)
        """
        if not raw_tokens:
            return None
        first = raw_tokens[0]
        first_pos = getattr(first, "pos", "") or ""
        first_detail = getattr(first, "pos_detail", "") or ""
        is_pred = first_pos in _PREDICATE_POS_SET or (
            first_pos == "名詞" and first_detail == "形容動詞語幹"
        )
        if not is_pred:
            return None

        base = getattr(first, "base_form", "") or first.surface
        if base == "*":
            base = first.surface
        surf_parts = [first.surface]
        read_parts = [first.reading or first.surface]
        i = 1
        n = len(raw_tokens)

        while i < n:
            cur = raw_tokens[i]
            cur_pos = getattr(cur, "pos", "") or ""
            cur_detail = getattr(cur, "pos_detail", "") or ""
            cur_base = getattr(cur, "base_form", "") or cur.surface
            if cur_base == "*":
                cur_base = cur.surface

            if cur_pos == "助動詞":
                surf_parts.append(cur.surface)
                read_parts.append(cur.reading or cur.surface)
                i += 1
                continue

            if cur_pos == "動詞" and (
                cur_detail == "接尾" or cur_base in ("れる", "られる", "せる", "させる")
            ):
                surf_parts.append(cur.surface)
                read_parts.append(cur.reading or cur.surface)
                i += 1
                continue

            if (
                cur_pos == "助詞"
                and cur.surface in ("て", "で")
                and i + 1 < n
                and (getattr(raw_tokens[i + 1], "base_form", "") or raw_tokens[i + 1].surface)
                in _SUBSIDIARY_VERBS
            ):
                nxt = raw_tokens[i + 1]
                surf_parts.append(cur.surface)
                read_parts.append(cur.reading or cur.surface)
                surf_parts.append(nxt.surface)
                read_parts.append(nxt.reading or nxt.surface)
                i += 2
                continue

            break

        return "".join(surf_parts), base, "".join(read_parts), i

    def _lookup_exact_japanese(
        self,
        term: str,
        *,
        matched_text: str | None = None,
        reasons: list[str] | None = None,
        preferred_reading: str = "",
        max_results: int = 20,
    ) -> list[TermEntry]:
        """Look up a single exact Japanese headword (expression + kana if kana) without deinflecting."""
        if not term:
            return []
        expr_rows = self.db.find_terms_by_expressions([term], language="ja")
        kana_rows = (
            self.db.find_terms_by_readings([katakana_to_hiragana(term, keep_prolonged=False)], language="ja")
            if is_kana(term)
            else []
        )
        expr_index, kana_index = self._index_rows(expr_rows, kana_rows)
        cand = DeinflectionCandidate(term=term, reasons=list(reasons or []))
        entries = self._resolve_candidates(
            matched_text if matched_text is not None else term,
            [cand],
            expr_index,
            kana_index,
            max_results=max_results,
        )
        if entries and preferred_reading and not has_kanji(preferred_reading):
            pref_hira = katakana_to_hiragana(preferred_reading, keep_prolonged=False)
            entries.sort(
                key=lambda e: 0
                if katakana_to_hiragana(e.reading or e.expression, keep_prolonged=False) == pref_hira
                else 1
            )
        return entries

    def _lookup_japanese_prefix_with_mecab(
        self,
        tail: str,
        tok: MorphTokenizer,
    ) -> LookupResult | None:
        """MeCab-first Japanese hover prefix lookup (with 2-3 morpheme idiom/compound check)."""
        raw_tokens = tok.tokenize(tail)
        if not raw_tokens:
            return None

        tok0 = raw_tokens[0]
        if tok0.pos in _PUNCT_POS_SET or not tok0.surface.strip():
            return None

        # Collect bounded multi-morpheme spans (3 -> 2 tokens) to preserve dictionary idioms/compounds
        # like お兄さん (お+兄さん) or 気がつく (気+が+つく) while skipping trailing sentence copulas.
        merged_spans: list[tuple[str, str]] = []
        for span_len in (3, 2):
            if len(raw_tokens) < span_len:
                continue
            slice_toks = raw_tokens[:span_len]
            if any(
                t.pos in _PUNCT_POS_SET
                or any(ch in _SENTENCE_BREAKS or ch.isspace() for ch in t.surface)
                for t in slice_toks
            ):
                continue
            if slice_toks[-1].pos in ("助動詞", "助詞"):
                continue
            joined_surf = "".join(t.surface for t in slice_toks)
            joined_read = "".join(t.reading or t.surface for t in slice_toks)
            merged_spans.append((joined_surf, joined_read))

        pred = self._extract_mecab_head_predicate(raw_tokens)

        query_exprs: list[str] = []
        query_kana: list[str] = []

        def _add_query(val: str) -> None:
            if val and val not in query_exprs:
                query_exprs.append(val)
            if val and is_kana(val):
                h = katakana_to_hiragana(val, keep_prolonged=False)
                if h and h not in query_kana:
                    query_kana.append(h)

        for surf, _rd in merged_spans:
            _add_query(surf)
        if pred is not None:
            _add_query(pred[0])
            _add_query(pred[1])
        _add_query(tok0.surface)
        if tok0.base_form and tok0.base_form != "*" and tok0.base_form != tok0.surface:
            _add_query(tok0.base_form)

        expr_rows = self.db.find_terms_by_expressions(query_exprs, language="ja")
        kana_rows = self.db.find_terms_by_readings(query_kana, language="ja")
        expr_index, kana_index = self._index_rows(expr_rows, kana_rows)

        def _rank_by_reading(entries: list[TermEntry], pref_read: str) -> list[TermEntry]:
            if not entries or not pref_read or has_kanji(pref_read):
                return entries
            pref_hira = katakana_to_hiragana(pref_read, keep_prolonged=False)
            return sorted(
                entries,
                key=lambda e: 0
                if katakana_to_hiragana(e.reading or e.expression, keep_prolonged=False) == pref_hira
                else 1,
            )

        # 1) Whole-word 3-token / 2-token dictionary match (e.g. お兄さん, 気がつく)
        for surf, rd in merged_spans:
            entries = self._resolve_candidates(
                surf, [DeinflectionCandidate(term=surf)], expr_index, kana_index, max_results=20
            )
            if entries:
                return self._build_exact_result(surf, _rank_by_reading(entries, rd))

        # 2) Leading conjugated predicate chain (e.g. 食べました -> 食べる, 食べていた -> 食べる)
        if pred is not None and pred[3] >= 2:
            pred_surf, pred_base, _pred_read, _cnt = pred
            cands = [DeinflectionCandidate(term=pred_surf)]
            if pred_base and pred_base != pred_surf:
                cands.append(DeinflectionCandidate(term=pred_base, reasons=[tok0.pos or "原形"]))
            entries = self._resolve_candidates(
                pred_surf, cands, expr_index, kana_index, max_results=20
            )
            if entries:
                return self._build_exact_result(pred_surf, _rank_by_reading(entries, tok0.reading))

        # 3) First MeCab token (surface or base_form)
        tok0_cands = [DeinflectionCandidate(term=tok0.surface)]
        if tok0.base_form and tok0.base_form != "*" and tok0.base_form != tok0.surface:
            tok0_cands.append(DeinflectionCandidate(term=tok0.base_form, reasons=[tok0.pos or "原形"]))
        entries = self._resolve_candidates(
            tok0.surface, tok0_cands, expr_index, kana_index, max_results=20
        )
        if entries:
            return self._build_exact_result(tok0.surface, _rank_by_reading(entries, tok0.reading))

        # 4) Compound kanji token recognized by MeCab (e.g. 中国人 in 中国人です) not directly in dict
        if len(tok0.surface) >= 2 and has_kanji(tok0.surface):
            compound_res = self._decompose_compound(tok0.surface)
            if (
                compound_res.is_compound_fallback
                and len(compound_res.components) >= 2
                and all(c.entries for c in compound_res.components)
            ):
                return compound_res

        return None

    def _resolve_english_candidates(
        self,
        surface: str,
        cand_terms: list[str],
        expr_index: dict[str, list[dict[str, Any]]],
        max_results: int = 20,
    ) -> list[TermEntry]:
        """Resolve ordered NLP English candidates: first matching candidate wins (no cross-lemma mixing)."""
        surf_clean = (surface or "").strip()
        surf_low = surf_clean.lower()
        if not surf_clean or not cand_terms:
            return []

        for term in cand_terms:
            rows = expr_index.get(term, ())
            if not rows:
                continue
            reason = [] if term.lower() == surf_low else ["lemma"]
            collected: list[tuple[tuple[int, int, int, int], TermEntry]] = []
            seen: set[tuple[Any, ...]] = set()
            for row in rows:
                dedup = _row_dedup_key(row)
                if dedup in seen:
                    continue
                seen.add(dedup)
                sk = (
                    int(row["dict_priority"]),
                    -int(row["score"]),
                    int(row["sequence"]),
                    int(row["id"]),
                )
                collected.append((sk, _row_to_term_entry(row, matched_text=surface, reasons=reason)))
            if collected:
                collected.sort(key=lambda item: item[0])
                return [entry for _, entry in collected[:max_results]]

        return []

    def _build_exact_result(
        self,
        query: str,
        exact_entries: list[TermEntry],
    ) -> LookupResult:
        top = exact_entries[0]
        suggested_reading = top.reading or top.expression
        suggested_furigana = build_furigana(top.expression, suggested_reading)
        pitches = self.db.find_pitch_accents(top.expression, top.reading)
        frequencies = self.db.find_frequencies(top.expression, top.reading)
        return LookupResult(
            query=query,
            exact_entries=exact_entries,
            components=[],
            suggested_reading=suggested_reading,
            suggested_furigana=suggested_furigana,
            pitches=pitches,
            frequencies=frequencies,
            is_compound_fallback=False,
        )

    def _decompose_with_tokenizer(
        self,
        text: str,
        tok: MorphTokenizer,
    ) -> LookupResult | None:
        """Hybrid decomposition: MeCab/Sudachi segmentation + readings merged with imported dictionaries."""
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
                # Never merge across sentence punctuation or whitespace
                if any(
                    t.pos in ("記号", "補助記号")
                    or any(ch in _SENTENCE_BREAKS or ch.isspace() for ch in t.surface)
                    for t in slice_toks
                ):
                    continue
                joined = "".join(t.surface for t in slice_toks)
                if joined != text:
                    merge_exprs.append(joined)

        # Also batch-fetch every single token's surface and base_form from imported dictionaries
        single_exprs: list[str] = []
        single_kana: list[str] = []
        for t in raw_tokens:
            single_exprs.append(t.surface)
            if t.base_form and t.base_form != t.surface:
                single_exprs.append(t.base_form)
            if is_kana(t.surface):
                single_kana.append(katakana_to_hiragana(t.surface, keep_prolonged=False))

        expr_rows = self.db.find_terms_by_expressions(merge_exprs + single_exprs, language="ja")
        kana_rows = self.db.find_terms_by_readings(single_kana, language="ja")
        expr_index, kana_index = self._index_rows(expr_rows, kana_rows)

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
                entries = self._resolve_candidates(joined, cands, expr_index, kana_index, max_results=6)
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
            entries = self._resolve_candidates(t.surface, cands, expr_index, kana_index, max_results=8)
            merged_segments.append((t.surface, t.base_form, t.reading, entries))
            i += 1

        # Build CompoundComponents combining MeCab readings with dictionary definitions
        components: list[CompoundComponent] = []
        dict_hit_notes: list[str] = []

        for idx, (seg_text, _base_form, morph_read, entries) in enumerate(merged_segments):
            prev_text = merged_segments[idx - 1][0] if idx > 0 else ""
            next_text = merged_segments[idx + 1][0] if idx + 1 < len(merged_segments) else ""

            reordered = (
                self._rank_component_entries(seg_text, entries, prev_text=prev_text, next_text=next_text)
                if entries
                else []
            )
            chosen = reordered[0] if reordered else None

            # Reading priority:
            # 1) MeCab/Sudachi context-aware hiragana reading (handles multi-reading kanji & unknown-to-dict nouns!)
            # 2) Ranked dictionary reading fallback (if MeCab returned empty/unknown '*')
            # 3) Literal surface (kana/punctuation)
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
            if (
                not reordered
                and len(seg_text) >= 2
                and has_kanji(seg_text)
            ):
                sub_dp = self._decompose_compound(seg_text)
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

        suggested_reading = "".join(c.reading for c in components)
        suggested_furigana = _join_furigana_parts([c.furigana for c in components])

        if dict_hit_notes:
            logger.debug("[词典关联] %s", ", ".join(dict_hit_notes))
        logger.debug(
            "[分词:%s+词典] %r -> %s | 读音=%r, 振假名=%r",
            tok.backend_name,
            text,
            " + ".join(f"{c.text}[{c.reading}]" for c in components),
            suggested_reading,
            suggested_furigana,
        )

        pitches = self.db.find_pitch_accents(text, suggested_reading)
        frequencies = self.db.find_frequencies(text, suggested_reading)

        return LookupResult(
            query=text,
            exact_entries=[],
            components=components,
            suggested_reading=suggested_reading,
            suggested_furigana=suggested_furigana,
            pitches=pitches,
            frequencies=frequencies,
            is_compound_fallback=True,
        )

    def _decompose_compound(self, text: str) -> LookupResult:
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

        expr_rows = self.db.find_terms_by_expressions(all_exprs, language="ja")
        kana_rows = self.db.find_terms_by_readings(all_kana, language="ja")
        expr_index, kana_index = self._index_rows(expr_rows, kana_rows)

        span_entries: dict[tuple[int, int], list[TermEntry]] = {}
        for span, cands in span_cands.items():
            sub = text[span[0] : span[1]]
            matched = self._resolve_candidates(
                sub, cands, expr_index, kana_index, max_results=10
            )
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
                    # Prefer segments that have at least one entry with a valid kana reading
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
                    # Gentle left-longest tie-breaker so multi-char prefixes win ties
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
                reordered = self._rank_component_entries(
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

        suggested_reading = "".join(c.reading for c in components)
        suggested_furigana = _join_furigana_parts([c.furigana for c in components])

        logger.debug(
            "[分词] %r 最终切分 (score=%.1f): %s -> 读音=%r, 振假名=%r",
            text,
            dp[n],
            " + ".join(f"{c.text}[{c.reading}]" for c in components),
            suggested_reading,
            suggested_furigana,
        )

        pitches = self.db.find_pitch_accents(text, suggested_reading)
        frequencies = self.db.find_frequencies(text, suggested_reading)

        return LookupResult(
            query=text,
            exact_entries=[],
            components=components,
            suggested_reading=suggested_reading,
            suggested_furigana=suggested_furigana,
            pitches=pitches,
            frequencies=frequencies,
            is_compound_fallback=True,
        )

    @staticmethod
    def _rank_component_entries(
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
