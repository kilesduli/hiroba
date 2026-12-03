"""Yomitan dictionary lookup engine coordinating Japanese/English lookup, sentence analysis, and compounds."""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
import re
import threading
from typing import Any

from hiroba.models import LookupResult, SentenceToken, TermEntry
from hiroba.yomitan.compound import (
    _HOVER_EXTEND_SUFFIXES,
    _inflected_reading,
    decompose_compound,
    decompose_with_tokenizer,
    rank_component_entries,
)
from hiroba.yomitan.database import DictionaryDatabase
from hiroba.yomitan.deinflector import DeinflectionCandidate, deinflect, rules_match
from hiroba.yomitan.furigana import (
    build_furigana,
    has_kanji,
    is_kana,
    is_kanji_char,
    katakana_to_hiragana,
)
from hiroba.yomitan.sentence import (
    _PUNCT_POS_SET,
    _SENTENCE_BREAKS,
    _join_furigana_parts,
    analyze_sentence_tokens as _analyze_sentence_tokens,
    annotate_plain_furigana as _annotate_plain_furigana_fn,
    annotate_sentence_furigana as _annotate_sentence_furigana,
    is_sentence as _is_sentence,
    merge_japanese_predicate_chain,
)
from hiroba.yomitan.structured_content import render_glossary
from hiroba.yomitan.tokenizer import MorphTokenizer

logger = logging.getLogger(__name__)

_MAX_SCAN_LEN = 24
_EN_PHRASE_PLACEHOLDERS = frozenset(
    {"something", "somebody", "sb", "sth", "oneself", "one"}
)


def _split_tags(raw: str) -> list[str]:
    return [t for t in raw.split() if t] if raw else []


def _is_all_kanji(text: str) -> bool:
    return bool(text) and all(is_kanji_char(c) for c in text)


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


def _rank_entries_by_reading(entries: list[TermEntry], preferred_reading: str) -> list[TermEntry]:
    """Stable-sort ``entries`` so entries matching ``preferred_reading`` come first."""
    if not entries or not preferred_reading or has_kanji(preferred_reading):
        return entries
    pref_hira = katakana_to_hiragana(preferred_reading, keep_prolonged=False)
    return sorted(
        entries,
        key=lambda e: 0
        if katakana_to_hiragana(e.reading or e.expression, keep_prolonged=False) == pref_hira
        else 1,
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

    variants = [v.strip() for v in (entry_expression or "").split("|") if v.strip()]
    for variant in variants:
        tokens = tuple(re.findall(r"[a-z]+", variant.lower()))
        if not tokens:
            continue
        if tokens in cand_token_sets:
            return True
        trimmed = list(tokens)
        while len(trimmed) > 1 and trimmed[-1] in _EN_PHRASE_PLACEHOLDERS:
            trimmed.pop()
        if tuple(trimmed) in cand_token_sets:
            return True
    return False


class YomitanLookupEngine:
    """High-level lookup engine combining MeCab/Sudachi and English NLP with Yomitan & MDX dicts."""

    def __init__(
        self,
        db: DictionaryDatabase,
        tokenizer: MorphTokenizer | None = None,
        use_morphological: bool = True,
        use_english_pos_tagger: bool = True,
    ) -> None:
        self.db = db
        self.use_morphological = bool(use_morphological)
        self.use_english_pos_tagger = bool(use_english_pos_tagger)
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

    @staticmethod
    def _build_english_result(query: str, entries: list[TermEntry]) -> LookupResult:
        from hiroba.language import extract_english_ipa_from_text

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
            query=query,
            exact_entries=entries,
            components=[],
            suggested_reading=ipa,
            suggested_furigana="",
            pitches=[],
            frequencies=[],
            is_compound_fallback=False,
        )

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
            cache_key = (
                int(db_ver),
                bool(self.use_morphological),
                bool(self.use_english_pos_tagger),
                query,
                int(max_results),
                sent_clean,
            )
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
        from hiroba.language import detect_language

        logger.debug("[查词] 开始查询: %r", query)

        # English lookup path: NLP lemmatization first (spaCy -> NLTK WordNet -> builtin rules)
        if detect_language(query) == "en":
            cand_terms = lemmatize_english_with_nlp(
                query,
                sentence=sentence,
                use_external=bool(self.use_english_pos_tagger),
            )
            expr_rows = self.db.find_terms_by_expressions(cand_terms, language="en")
            expr_index, _kana_index = self._index_rows(expr_rows, [])
            en_entries = self._resolve_english_candidates(
                query, cand_terms, expr_index, max_results=max_results
            )
            if en_entries:
                res = self._build_english_result(query, en_entries)
                logger.debug(
                    "[查词:EN] 命中 %r: %d 条 (IPA=%r @ %s)",
                    query,
                    len(en_entries),
                    res.suggested_reading,
                    en_entries[0].dictionary,
                )
                return res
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
                hybrid_res = self._decompose_with_tokenizer(query, tok, raw_tokens=raw_tokens)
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
        return _is_sentence(
            text,
            tokenizer=self.tokenizer,
            has_single_dict_hit=lambda q: bool(self._lookup_single(q, max_results=1)),
        )

    def analyze_sentence_tokens(self, sentence: str) -> list[SentenceToken]:
        """Split a sentence into clickable SentenceToken chips with exact character spans."""
        return _analyze_sentence_tokens(
            sentence,
            tokenizer=self.tokenizer,
            decompose_compound_fn=self._decompose_compound,
        )

    def _annotate_plain_furigana(self, plain: str) -> str:
        return _annotate_plain_furigana_fn(
            plain,
            tokenizer=self.tokenizer,
            decompose_with_tokenizer_fn=lambda txt, tok, rtoks: self._decompose_with_tokenizer(
                txt, tok, raw_tokens=rtoks
            ),
            decompose_compound_fn=self._decompose_compound,
        )

    def annotate_sentence_furigana(self, sentence: str) -> str:
        """Return Anki bracket furigana for a sentence, preserving ``<b>...</b>`` highlights."""
        return _annotate_sentence_furigana(
            sentence,
            tokenizer=self.tokenizer,
            decompose_with_tokenizer_fn=lambda txt, tok, rtoks: self._decompose_with_tokenizer(
                txt, tok, raw_tokens=rtoks
            ),
            decompose_compound_fn=self._decompose_compound,
        )

    def lookup_sentence_prefix(self, sentence: str, offset: int = 0) -> LookupResult:
        """Look up the longest matching Japanese or English word/phrase starting at sentence[offset:]."""
        if not sentence or offset < 0 or offset >= len(sentence):
            return LookupResult(query="")

        from hiroba.english_pos import lemmatize_english_with_nlp
        from hiroba.language import detect_language, lemmatize_english_candidates

        raw_tail = sentence[offset : offset + max(_MAX_SCAN_LEN, 48)]
        if detect_language(raw_tail) == "en":
            word_matches = list(re.finditer(r"[A-Za-z]+(?:['’-][A-Za-z]+)*", raw_tail))
            if not word_matches:
                return LookupResult(query="")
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
                    else lemmatize_english_with_nlp(
                        sp,
                        sentence=sentence,
                        use_external=bool(self.use_english_pos_tagger),
                    )
                )
                span_cand_terms[sp] = c_terms
                all_exprs.extend(c_terms)

            expr_rows = self.db.find_terms_by_expressions(all_exprs, language="en")
            expr_index, _kana_index = self._index_rows(expr_rows, [])
            for sp in phrase_spans:
                entries = self._resolve_english_candidates(
                    sp, span_cand_terms[sp], expr_index, max_results=20
                )
                if entries and " " in sp:
                    cand_terms = span_cand_terms[sp]
                    entries = [
                        e
                        for e in entries
                        if _english_phrase_entry_matches_candidates(e.expression, cand_terms)
                    ]
                if entries:
                    return self._build_english_result(sp, entries)
            return LookupResult(query=phrase_spans[-1])

        raw_tail = sentence[offset : offset + _MAX_SCAN_LEN]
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
        all_exprs = []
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

        def _collect_rows(
            rows: list[dict[str, Any]] | tuple[dict[str, Any], ...],
            cand: DeinflectionCandidate,
            tier: int,
        ) -> None:
            is_orig = len(cand.reasons) == 0
            reason_len = len(cand.reasons)
            for row in rows:
                row_rules = _split_tags(str(row["rules"] or ""))
                row_def_tags = _split_tags(str(row["definition_tags"] or ""))
                if not is_orig and not rules_match(cand.rules, row_rules, row_def_tags):
                    continue
                dedup = _row_dedup_key(row)
                if dedup in seen_row_keys:
                    continue
                seen_row_keys.add(dedup)
                sort_key = (
                    tier,
                    reason_len,
                    int(row["dict_priority"]),
                    -int(row["score"]),
                    int(row["sequence"]),
                    int(row["id"]),
                )
                ranked.append((sort_key, row, cand.reasons))

        for cand in candidates:
            is_orig = len(cand.reasons) == 0
            _collect_rows(expr_index.get(cand.term, ()), cand, 0 if is_orig else 2)
            if is_kana(cand.term):
                hira = katakana_to_hiragana(cand.term, keep_prolonged=False)
                _collect_rows(kana_index.get(hira, ()), cand, 1 if is_orig else 3)

        ranked.sort(key=lambda item: item[0])
        return [
            _row_to_term_entry(row, matched_text=surface, reasons=reasons)
            for _, row, reasons in ranked[:max_results]
        ]

    @staticmethod
    def _extract_mecab_head_predicate(
        raw_tokens: list[Any],
    ) -> tuple[str, str, str, int] | None:
        """Merge a leading Japanese predicate + inflection/subsidiary chain from MeCab tokens."""
        return merge_japanese_predicate_chain(
            raw_tokens,
            0,
            allow_na_adj_stem=True,
            restrict_aux_bases=False,
            include_subsidiary=True,
        )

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
        return _rank_entries_by_reading(entries, preferred_reading)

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

        # 1) Whole-word 3-token / 2-token dictionary match (e.g. お兄さん, 気がつく)
        for surf, rd in merged_spans:
            entries = self._resolve_candidates(
                surf, [DeinflectionCandidate(term=surf)], expr_index, kana_index, max_results=20
            )
            if entries:
                return self._build_exact_result(surf, _rank_entries_by_reading(entries, rd))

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
                return self._build_exact_result(
                    pred_surf, _rank_entries_by_reading(entries, tok0.reading)
                )

        # 3) First MeCab token (surface or base_form)
        tok0_cands = [DeinflectionCandidate(term=tok0.surface)]
        if tok0.base_form and tok0.base_form != "*" and tok0.base_form != tok0.surface:
            tok0_cands.append(DeinflectionCandidate(term=tok0.base_form, reasons=[tok0.pos or "原形"]))
        entries = self._resolve_candidates(
            tok0.surface, tok0_cands, expr_index, kana_index, max_results=20
        )
        if entries:
            return self._build_exact_result(
                tok0.surface, _rank_entries_by_reading(entries, tok0.reading)
            )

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
        *,
        raw_tokens: list[Any] | None = None,
    ) -> LookupResult | None:
        return decompose_with_tokenizer(
            self.db,
            text,
            tok,
            raw_tokens=raw_tokens,
            index_rows_fn=self._index_rows,
            resolve_candidates_fn=lambda s, c, ei, ki, mr: self._resolve_candidates(
                s, c, ei, ki, max_results=mr
            ),
            decompose_compound_fn=self._decompose_compound,
        )

    def _decompose_compound(self, text: str) -> LookupResult:
        return decompose_compound(
            self.db,
            text,
            index_rows_fn=self._index_rows,
            resolve_candidates_fn=lambda s, c, ei, ki, mr: self._resolve_candidates(
                s, c, ei, ki, max_results=mr
            ),
        )

    @staticmethod
    def _rank_component_entries(
        seg_text: str,
        entries: list[TermEntry],
        prev_text: str,
        next_text: str,
    ) -> list[TermEntry]:
        return rank_component_entries(seg_text, entries, prev_text=prev_text, next_text=next_text)


__all__ = [
    "YomitanLookupEngine",
    "_english_phrase_entry_matches_candidates",
    "_inflected_reading",
    "_join_furigana_parts",
]
