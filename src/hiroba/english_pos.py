"""Dictionary-independent English POS tagger, lemmatizer, and POS-section ranking/formatting.

Mirrors ``hiroba.yomitan.tokenizer`` (MeCab/Sudachi) for English: runs completely
independently of any imported Yomitan/MDX dictionaries so contextual POS ranking
works with zero dictionary lookups.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from typing import Any, Callable

from hiroba.dictionaries.parsers import POSSection, parse_term_entries
from hiroba.language import (
    is_cvc_silent_e_stem,
    lemmatize_english_candidates,
    normalize_english_pos,
    tokenize_english_sentence,
)
from hiroba.models import SentenceToken, TermEntry, strip_bold_tags

logger = logging.getLogger(__name__)

# Penn Treebank & Universal Dependencies POS tags -> canonical Hiroba English POS
_PENN_AND_UD_POS_MAP: dict[str, str] = {
    # Adjectives
    "JJ": "adjective",
    "JJR": "adjective",
    "JJS": "adjective",
    "ADJ": "adjective",
    # Verbs
    "VB": "verb",
    "VBD": "verb",
    "VBG": "verb",
    "VBN": "verb",
    "VBP": "verb",
    "VBZ": "verb",
    "MD": "verb",
    "VERB": "verb",
    "AUX": "verb",
    # Nouns
    "NN": "noun",
    "NNS": "noun",
    "NNP": "noun",
    "NNPS": "noun",
    "NOUN": "noun",
    "PROPN": "noun",
    # Adverbs
    "RB": "adverb",
    "RBR": "adverb",
    "RBS": "adverb",
    "WRB": "adverb",
    "RP": "adverb",
    "ADV": "adverb",
    # Prepositions / Conjunctions / Pronouns / Determiners / Interjections
    "IN": "preposition",
    "ADP": "preposition",
    "CC": "conjunction",
    "CCONJ": "conjunction",
    "SCONJ": "conjunction",
    "PRP": "pronoun",
    "PRP$": "pronoun",
    "WP": "pronoun",
    "WP$": "pronoun",
    "PRON": "pronoun",
    "DT": "determiner",
    "PDT": "determiner",
    "WDT": "determiner",
    "DET": "determiner",
    "UH": "interjection",
    "INTJ": "interjection",
}

_SPACY_MODEL_CANDIDATES = (
    "en_core_web_sm",
    "en_core_web_md",
    "en_core_web_lg",
    "en_core_web_trf",
)

# Pure dictionary-free lexical & morphological sets for the builtin rule fallback
_EN_DETERMINERS = frozenset(
    {
        "a", "an", "the", "this", "that", "these", "those",
        "my", "your", "his", "her", "its", "our", "their",
        "some", "any", "no", "every", "each", "either", "neither",
        "much", "many", "few", "little", "several", "another", "other", "such",
    }
)
_EN_PURE_MODALS = frozenset(
    {
        "will", "would", "shall", "should", "can", "could", "may", "might", "must",
        "won't", "wouldn't", "can't", "cannot", "couldn't", "shouldn't", "mustn't",
    }
)
_EN_MODALS_AUX = _EN_PURE_MODALS | frozenset(
    {
        "do", "does", "did", "don't", "doesn't", "didn't",
        "have", "has", "had", "haven't", "hasn't", "hadn't",
    }
)
_EN_LINKING_VERBS = frozenset(
    {
        "be", "am", "is", "are", "was", "were", "been", "being",
        "seem", "seems", "seemed", "appear", "appears", "appeared",
        "become", "becomes", "became", "look", "looks", "looked",
        "feel", "feels", "felt", "sound", "sounds", "sounded",
        "taste", "tastes", "tasted", "smell", "smells", "smelled",
        "remain", "remains", "remained", "stay", "stays", "stayed",
    }
)
_EN_DEGREE_ADVERBS = frozenset(
    {
        "very", "so", "too", "quite", "rather", "really", "extremely",
        "fairly", "pretty", "almost", "more", "most", "less", "least",
        "totally", "completely", "absolutely", "somewhat",
    }
)
_EN_SUBJECT_PRONOUNS = frozenset({"i", "you", "he", "she", "it", "we", "they", "who"})
_EN_PREPOSITIONS = frozenset(
    {
        "in", "on", "at", "of", "for", "with", "by", "from", "about",
        "into", "through", "over", "under", "after", "before", "between",
        "against", "during", "without", "around", "among", "upon", "toward", "towards",
    }
)
_EN_CONJUNCTIONS = frozenset(
    {
        "and", "or", "but", "nor", "yet", "so", "if", "when", "while",
        "because", "although", "though", "that", "which",
    }
)
_EN_COMMON_FINITE_VERBS = frozenset(
    {
        "love", "loved", "loves", "like", "liked", "likes", "hate", "hated", "hates",
        "want", "wanted", "wants", "need", "needed", "needs", "make", "made", "makes",
        "have", "had", "has", "get", "got", "gets", "give", "gave", "gives",
        "take", "took", "takes", "see", "saw", "sees", "find", "found", "finds",
        "buy", "bought", "buys", "eat", "ate", "eats", "play", "played", "plays",
        "read", "write", "wrote", "writes", "build", "built", "builds",
        "use", "used", "uses", "wear", "wore", "wears", "hold", "held", "holds",
        "bring", "brought", "brings", "keep", "kept", "keeps", "tell", "told", "tells",
        "show", "showed", "shows", "create", "created", "creates",
        "enjoy", "enjoyed", "enjoys", "prefer", "preferred", "prefers",
        "run", "ran", "runs", "walk", "walked", "walks", "speak", "spoke", "speaks",
        "talk", "talked", "talks", "work", "worked", "works", "move", "moved", "moves",
        "heard", "watched", "noticed", "remembered", "forgot", "chose", "sent",
    }
)
_NOUN_SUFFIXES = (
    "tion", "sion", "ment", "ness", "ity", "ship", "ance", "ence", "ism", "ist",
    "hood", "dom", "age", "ure", "ings", "things", "thing",
)
_ADJ_SUFFIXES = ("ous", "ful", "less", "ive", "able", "ible", "ish", "ary", "ory")
_VERB_SUFFIXES = ("ize", "ise", "ify")


def map_tag_to_canonical_pos(tag: str) -> str:
    """Map a Penn Treebank or Universal Dependencies tag to Hiroba's canonical POS."""
    if not tag:
        return ""
    return _PENN_AND_UD_POS_MAP.get(tag.strip().upper(), "")


def _looks_like_noun_dictionary_free(tok: SentenceToken | None) -> bool:
    """Pure morphological/closed-class check for whether a neighbor token can be a noun."""
    if tok is None or tok.is_punctuation:
        return False
    low = tok.surface.lower()
    if (
        low in _EN_DETERMINERS
        or low in _EN_MODALS_AUX
        or low in _EN_PREPOSITIONS
        or low in _EN_CONJUNCTIONS
        or low in _EN_SUBJECT_PRONOUNS
        or low in _EN_LINKING_VERBS
        or low in _EN_DEGREE_ADVERBS
        or low in ("to", "not", "there", "here")
    ):
        return False
    if low.endswith("ly") and len(low) > 4:
        return False
    if low in _EN_COMMON_FINITE_VERBS:
        return False
    if low.endswith(_VERB_SUFFIXES) and len(low) > 5:
        return False
    return True


def _looks_like_finite_verb_dictionary_free(tok: SentenceToken | None) -> bool:
    """Pure morphological/closed-class check for whether a left neighbor is a finite verb."""
    if tok is None or tok.is_punctuation:
        return False
    low = tok.surface.lower()
    if low in _EN_COMMON_FINITE_VERBS or low in _EN_LINKING_VERBS:
        return True
    if low.endswith(("ed", "ing")) and len(low) > 4:
        return True
    if low.endswith(_VERB_SUFFIXES) and len(low) > 4:
        return True
    return False


def _find_target_token_index(
    tokens: list[SentenceToken],
    word: str,
    raw_sentence: str,
) -> int | None:
    """Locate target word index inside tokenized sentence (preferring <b>bold</b> span)."""
    if not tokens:
        return None

    low_raw = (raw_sentence or "").lower()
    b_start = low_raw.find("<b>")
    b_end = low_raw.find("</b>", b_start + 3) if b_start != -1 else -1
    if b_start != -1 and b_end != -1:
        plain_start = len(strip_bold_tags(raw_sentence[:b_start]))
        plain_end = plain_start + len(strip_bold_tags(raw_sentence[b_start + 3 : b_end]))
        for i, t in enumerate(tokens):
            if not t.is_punctuation and t.start >= plain_start and t.end <= plain_end:
                return i

    target_low = (word or "").strip().lower()
    if not target_low:
        return None

    for i, t in enumerate(tokens):
        if not t.is_punctuation and t.surface.lower() == target_low:
            return i
    for i, t in enumerate(tokens):
        if not t.is_punctuation and t.base_form.lower() == target_low:
            return i

    target_lemmas = set(lemmatize_english_candidates(target_low))
    for i, t in enumerate(tokens):
        if t.is_punctuation:
            continue
        surf_low = t.surface.lower()
        if surf_low in target_lemmas or target_low in lemmatize_english_candidates(surf_low):
            return i
    return None


def _apply_hard_grammar_guards(
    tokens: list[SentenceToken],
    target_idx: int,
    predicted: str,
    candidate_poses: list[str],
) -> str:
    """Correct unambiguous English syntactic errors from Penn Treebank lexical priors.

    Examples caught on real NLTK averaged_perceptron_tagger_eng:
    - "I will book a room." -> NLTK tags 'book' as NN after MD 'will' -> force 'verb'.
    - "The car is fast."    -> NLTK tags 'fast' as RB after VBZ 'is'  -> force 'adjective'.
    """
    if not (0 <= target_idx < len(tokens)):
        return predicted

    surf_low = tokens[target_idx].surface.lower()
    left = tokens[target_idx - 1] if target_idx > 0 else None
    right = tokens[target_idx + 1] if target_idx + 1 < len(tokens) else None
    left_low = left.surface.lower() if (left and not left.is_punctuation) else ""
    right_low = right.surface.lower() if (right and not right.is_punctuation) else ""
    right_is_end = (
        (right is None)
        or right.is_punctuation
        or right_low in _EN_PREPOSITIONS
        or right_low in _EN_CONJUNCTIONS
    )

    # 1) Pure modal verb + bare verb (never a noun directly after 'will'/'can'/'must'/...)
    if left_low in _EN_PURE_MODALS and predicted == "noun" and "verb" in candidate_poses:
        return "verb"

    # 2) Linking verb + flat adjective at clause end ("is fast.", "was hard.", "looks great.")
    if (
        left_low in _EN_LINKING_VERBS
        and right_is_end
        and predicted == "adverb"
        and "adjective" in candidate_poses
        and not surf_low.endswith("ly")
    ):
        return "adjective"

    return predicted


def infer_pos_builtin_rules(
    tokens: list[SentenceToken],
    target_idx: int,
    word: str,
    candidate_poses: list[str],
) -> str | None:
    """Zero-dependency syntactic + morphological POS ranker (never queries any dictionary)."""
    if len(candidate_poses) <= 1 or not (0 <= target_idx < len(tokens)):
        return candidate_poses[0] if candidate_poses else None

    target = tokens[target_idx]
    surf_low = target.surface.lower()
    word_low = (word or "").strip().lower()

    left = tokens[target_idx - 1] if target_idx > 0 else None
    left2 = tokens[target_idx - 2] if target_idx > 1 else None
    right = tokens[target_idx + 1] if target_idx + 1 < len(tokens) else None

    left_low = left.surface.lower() if (left and not left.is_punctuation) else ""
    left2_low = left2.surface.lower() if (left2 and not left2.is_punctuation) else ""
    right_low = right.surface.lower() if (right and not right.is_punctuation) else ""

    right_is_end = (
        (right is None)
        or right.is_punctuation
        or right_low in _EN_PREPOSITIONS
        or right_low in _EN_CONJUNCTIONS
    )
    right_is_noun = _looks_like_noun_dictionary_free(right)
    left_is_det = left_low in _EN_DETERMINERS
    left_is_modal_aux = left_low in _EN_MODALS_AUX
    left_is_linking = left_low in _EN_LINKING_VERBS
    left_is_deg_adv = left_low in _EN_DEGREE_ADVERBS
    left_is_prep = left_low in _EN_PREPOSITIONS
    left_is_finite_verb = _looks_like_finite_verb_dictionary_free(left)

    scores: dict[str, float] = {p: 0.0 for p in candidate_poses}

    # Morphological suffix priors
    if surf_low.endswith("ly") and len(surf_low) > 4 and "adverb" in scores:
        scores["adverb"] += 2.0
    if surf_low.endswith(_ADJ_SUFFIXES) and len(surf_low) > 4 and "adjective" in scores:
        scores["adjective"] += 1.5
    if surf_low.endswith(_NOUN_SUFFIXES) and len(surf_low) > 4 and "noun" in scores:
        scores["noun"] += 1.5

    # 1) Infinitive "to + VERB"
    if left_low == "to":
        if "verb" in scores:
            scores["verb"] += 4.5
        if right_is_noun and not right_is_end and "adjective" in scores:
            scores["adjective"] += 1.0

    # 2) Modal / Auxiliary + VERB
    if left_is_modal_aux:
        if "verb" in scores:
            scores["verb"] += 5.0
        if "adjective" in scores and left_low in ("have", "has", "had") and right_is_noun:
            scores["adjective"] += 6.0
            if "verb" in scores:
                scores["verb"] -= 3.0

    # 3) Determiner / Possessive + TARGET
    if left_is_det:
        if right_is_noun and not right_is_end:
            if "adjective" in scores:
                scores["adjective"] += 5.5
            if "noun" in scores:
                scores["noun"] += 1.5
            if "verb" in scores:
                scores["verb"] -= 4.0
        else:
            if "noun" in scores:
                scores["noun"] += 5.5
            if "verb" in scores:
                scores["verb"] -= 4.0

    # 4) Degree adverb + TARGET
    if left_is_deg_adv:
        if "adjective" in scores:
            scores["adjective"] += 4.0
        if "adverb" in scores:
            scores["adverb"] += 3.5 if (right_is_end and left2_low not in _EN_LINKING_VERBS) else 1.5
        if "verb" in scores:
            scores["verb"] -= 3.0

    # 5) Linking verb + TARGET
    if left_is_linking:
        if right_is_noun and not right_is_end:
            if "adjective" in scores:
                scores["adjective"] += 4.5
        else:
            if "adjective" in scores:
                scores["adjective"] += 4.0
        if "verb" in scores and not surf_low.endswith(("ed", "ing")):
            scores["verb"] -= 3.0

    # 6) Finite / Transitive verb + TARGET
    if left_is_finite_verb and not left_is_linking and not left_is_modal_aux:
        if right_is_noun and not right_is_end:
            if "adjective" in scores:
                scores["adjective"] += 5.5
            if "noun" in scores:
                scores["noun"] += 2.0
            if "verb" in scores:
                scores["verb"] -= 4.5
        elif right_is_end:
            if "adverb" in scores:
                scores["adverb"] += 4.5
            if "noun" in scores:
                scores["noun"] += 3.0
            if "verb" in scores:
                scores["verb"] -= 3.5

    # 7) Preposition + TARGET
    if left_is_prep:
        if right_is_noun and not right_is_end:
            if "adjective" in scores:
                scores["adjective"] += 4.0
        elif right_is_end:
            if "noun" in scores:
                scores["noun"] += 4.0
        if "verb" in scores and not surf_low.endswith("ing"):
            scores["verb"] -= 3.5

    # 8) Subject pronoun + TARGET
    if left_low in _EN_SUBJECT_PRONOUNS and "verb" in scores:
        scores["verb"] += 4.5

    # 9) Right neighbor clues
    if right_low == "to" and "verb" in scores and not left_is_det:
        scores["verb"] += 2.5
    if right_low in _EN_DETERMINERS and "verb" in scores and not left_is_det:
        scores["verb"] += 3.0
    if right_low in ("that", "what", "how") and "verb" in scores and not left_is_det:
        scores["verb"] += 2.0

    # 10) Surface inflection clues
    if word_low and surf_low != word_low:
        if surf_low.endswith(("ed", "ing")) and "verb" in scores and not left_is_det:
            scores["verb"] += 3.0
        elif surf_low.endswith("s") and left_low in ("he", "she", "it") and "verb" in scores:
            scores["verb"] += 3.0

    best_pos = max(candidate_poses, key=lambda p: scores[p])
    if scores[best_pos] <= 0.0:
        return None
    return best_pos


def _rank_wordnet_morphy_lemmas(word: str, pos: str, lemmas: list[str]) -> list[str]:
    """Order WordNet ``_morphy`` lemmas using English orthographic rules.

    NLTK's ``WordNetLemmatizer.lemmatize()`` selects ``min(lemmas, key=len)``,
    which corrupts silent-e verbs and adjectives whenever a shorter non-e
    headword also exists in WordNet (e.g. ``sloping``/``sloped``/``slopes`` ->
    ``['slope', 'slop']`` picks ``'slop'``; ``hoping`` -> ``'hop'``; ``cutest``
    -> ``'cut'``).
    """
    if len(lemmas) <= 1:
        return lemmas

    lemma_set = set(lemmas)
    suffix = ""
    stem = ""
    if pos == "v":
        for suf in ("ing", "ed", "es"):
            if len(word) > len(suf) + 1 and word.endswith(suf):
                cand_stem = word[: -len(suf)]
                if cand_stem in lemma_set and (cand_stem + "e") in lemma_set:
                    suffix = suf
                    stem = cand_stem
                    break
    elif pos in ("a", "s"):
        for suf in ("est", "er"):
            if len(word) > len(suf) + 1 and word.endswith(suf):
                cand_stem = word[: -len(suf)]
                if cand_stem in lemma_set and (cand_stem + "e") in lemma_set:
                    suffix = suf
                    stem = cand_stem
                    break

    if not stem:
        return lemmas

    if suffix == "es":
        # Non-sibilant stems (slop -> slops, hope -> hopes) cannot take -es directly
        prefer_silent_e = not stem.endswith(("s", "x", "z", "ch", "sh", "o"))
    elif suffix == "ing" and stem.endswith("ng"):
        # -nge verbs retain 'e' before -ing (singeing/swingeing); -ng + ing -> sing/swing
        prefer_silent_e = False
    elif is_cvc_silent_e_stem(stem):
        # Single-consonant CVC stem (sloping -> slope, hoping -> hope, cutest -> cute)
        prefer_silent_e = True
    else:
        return lemmas

    first, second = (stem + "e", stem) if prefer_silent_e else (stem, stem + "e")
    rest = [lem for lem in lemmas if lem not in (first, second)]
    return [first, second, *rest]


def _wordnet_lemmatize_candidates(wnl: Any, word: str, pos: str) -> list[str]:
    """Return ordered WordNet lemmas (excluding ``word`` itself) for ``(word, pos)``."""
    morphy_fn = getattr(wnl, "_morphy", None)
    if callable(morphy_fn):
        raw_lemmas = morphy_fn(word, pos) or []
        seen: list[str] = []
        for item in raw_lemmas:
            cand = str(item or "").strip().lower()
            if cand and cand not in seen:
                seen.append(cand)
        if not seen:
            return []
        others = [cand for cand in seen if cand != word]
        if not others:
            return []
        if word in seen and pos == "v":
            others = [cand for cand in others if len(cand) < len(word)]
        return _rank_wordnet_morphy_lemmas(word, pos, others)

    # Compatibility fallback for custom/mock lemmatizers exposing only .lemmatize()
    lemma = str(wnl.lemmatize(word, pos) or "").strip().lower()
    return [lemma] if lemma and lemma != word else []


class EnglishPOSTagger:
    """Dictionary-free English contextual POS tagger & lemmatizer (spaCy -> NLTK/WordNet -> builtin)."""

    _CANONICAL_TO_WORDNET_POS: dict[str, str] = {
        "verb": "v",
        "noun": "n",
        "adjective": "a",
        "adverb": "r",
    }

    def __init__(
        self,
        *,
        backend_override: str | None = None,
        nltk_tagger_fn: Callable[[list[str]], list[tuple[str, str]]] | None = None,
        spacy_nlp: Any | None = None,
        wordnet_lemmatizer: Any | None = None,
    ) -> None:
        self._backend: str = "builtin"
        self._detail: str = ""
        self._nltk_tagger_fn = nltk_tagger_fn
        self._spacy_nlp = spacy_nlp
        self._wordnet_lemmatizer = wordnet_lemmatizer
        self._cache_lock = threading.Lock()
        self._infer_cache: OrderedDict[tuple[str, str, tuple[str, ...], bool], tuple[str | None, str]] = OrderedDict()
        self._detect_backend(backend_override=backend_override)
        if self._wordnet_lemmatizer is None and self._backend != "builtin" and backend_override != "builtin":
            self._detect_wordnet()

    @property
    def backend_name(self) -> str:
        return self._backend

    @property
    def has_external_backend(self) -> bool:
        return self._backend in ("spacy", "nltk")

    @property
    def has_wordnet_lemmatizer(self) -> bool:
        return self._wordnet_lemmatizer is not None

    @property
    def detail(self) -> str:
        return self._detail

    def _detect_wordnet(self) -> None:
        try:
            import nltk  # type: ignore[import-not-found]
            from nltk.stem import WordNetLemmatizer  # type: ignore[import-not-found]

            found = False
            for res in ("corpora/wordnet", "corpora/wordnet.zip"):
                try:
                    nltk.data.find(res)
                    found = True
                    break
                except LookupError:
                    continue
            if found:
                wnl = WordNetLemmatizer()
                wnl.lemmatize("raced", "v")
                self._wordnet_lemmatizer = wnl
                if self._backend == "nltk":
                    self._detail = "NLTK 平均感知机 + WordNet 词元还原已就绪（离线统计标注与原型还原）"
        except Exception:
            self._wordnet_lemmatizer = None

    def _detect_backend(self, backend_override: str | None = None) -> None:
        wanted = (backend_override or "").strip().lower()

        if wanted in ("", "spacy"):
            if self._spacy_nlp is not None:
                self._backend = "spacy"
                self._detail = "spaCy 已就绪（自定义实例）"
                return
            try:
                import spacy  # type: ignore[import-not-found]

                for model_name in _SPACY_MODEL_CANDIDATES:
                    try:
                        self._spacy_nlp = spacy.load(model_name, disable=["ner"])
                        self._backend = "spacy"
                        self._detail = f"spaCy 已就绪 ({model_name})"
                        return
                    except Exception:
                        continue
            except Exception:
                pass
            if wanted == "spacy":
                self._backend = "builtin"
                self._detail = "未安装 spaCy 英文模型"
                return

        if wanted in ("", "nltk"):
            if self._nltk_tagger_fn is not None:
                self._backend = "nltk"
                self._detail = "NLTK 平均感知机已就绪（离线统计标注）"
                return
            try:
                import nltk  # type: ignore[import-not-found]

                # Verify tagger data is downloaded locally (never auto-download silently at lookup time)
                has_data = False
                for res in (
                    "taggers/averaged_perceptron_tagger_eng",
                    "taggers/averaged_perceptron_tagger",
                ):
                    try:
                        nltk.data.find(res)
                        has_data = True
                        break
                    except LookupError:
                        continue
                if has_data:
                    self._nltk_tagger_fn = nltk.pos_tag
                    self._backend = "nltk"
                    self._detail = "NLTK 平均感知机已就绪（运行 hiroba-setup 可补装 WordNet 词元还原）"
                    return
                self._backend = "builtin"
                self._detail = (
                    "已安装 nltk，但缺少词性数据包；请运行 hiroba-setup 或："
                    "python3 -c \"import nltk, nltk.pathsec as ps; ps.ENFORCE = False; "
                    "nltk.download('averaged_perceptron_tagger_eng'); nltk.download('wordnet')\""
                )
                return
            except Exception:
                pass
            if wanted == "nltk":
                self._backend = "builtin"
                self._detail = (
                    "未安装 NLTK。推荐安装（纯 Python，兼容 Python 3.15）："
                    "pip install nltk && hiroba-setup"
                )
                return

        self._backend = "builtin"
        self._detail = (
            "未安装 NLTK / spaCy，当前使用内置零依赖句法规则。"
            "安装推荐：pip install nltk && hiroba-setup"
        )

    def _run_spacy_doc(self, words: list[str]) -> Any | None:
        """Run spaCy pipeline on pre-tokenized ``words`` preserving 1:1 token alignment.

        Constructs ``Doc(nlp.vocab, words=words)`` so contractions (``don't``) and
        hyphenated compounds (``well-known``) are never re-split and cannot shift
        ``doc[idx]``.
        """
        if not words or self._spacy_nlp is None:
            return None
        if hasattr(self._spacy_nlp, "vocab") and hasattr(self._spacy_nlp, "pipeline"):
            try:
                from spacy.tokens import Doc  # type: ignore[import-not-found]

                doc = Doc(self._spacy_nlp.vocab, words=words)
                for _name, proc in self._spacy_nlp.pipeline:
                    doc = proc(doc)
                if len(doc) == len(words):
                    return doc
            except Exception as exc:
                logger.debug("[英文NLP:spacy] Doc 管线异常，尝试回退: %s", exc)
        # Fallback for duck-typed mock spaCy callables in tests (require exact 1:1 alignment)
        try:
            doc = self._spacy_nlp(" ".join(words))
            if len(doc) == len(words):
                return doc
        except Exception as exc:
            logger.debug("[英文NLP:spacy] 调用异常，回退下一步: %s", exc)
        return None

    def tag_tokens(self, tokens: list[SentenceToken]) -> list[str]:
        """Return canonical English POS per token using spaCy or NLTK (empty list on builtin)."""
        if not tokens:
            return []

        surfaces = [t.surface for t in tokens]

        if self._backend == "spacy" and self._spacy_nlp is not None:
            doc = self._run_spacy_doc(surfaces)
            if doc is not None:
                return [
                    map_tag_to_canonical_pos(getattr(tok, "tag_", "") or getattr(tok, "pos_", ""))
                    for tok in doc
                ]

        if self._backend == "nltk" and self._nltk_tagger_fn is not None:
            try:
                tagged = self._nltk_tagger_fn(surfaces)
                return [map_tag_to_canonical_pos(tag) for _w, tag in tagged]
            except Exception as exc:
                logger.debug("[英文词性:nltk] 标注异常，回退内置规则: %s", exc)

        return []

    def infer_pos(
        self,
        word: str,
        sentence: str,
        candidate_poses: list[str],
        *,
        tokens: list[SentenceToken],
        use_external: bool = True,
    ) -> tuple[str | None, str]:
        """Infer the contextual POS of ``word`` in ``sentence`` among ``candidate_poses``.

        Returns ``(canonical_pos_or_None, backend_used)`` without touching any dictionary.
        """
        if len(candidate_poses) <= 1 or not (sentence or "").strip():
            return (candidate_poses[0] if candidate_poses else None), "single"

        cache_key = (
            (word or "").strip().lower(),
            (sentence or "").strip(),
            tuple(candidate_poses),
            bool(use_external),
        )
        with self._cache_lock:
            cached = self._infer_cache.get(cache_key)
            if cached is not None:
                self._infer_cache.move_to_end(cache_key)
                return cached

        idx = _find_target_token_index(tokens, word, sentence)
        if idx is None:
            return None, "none"

        result: tuple[str | None, str] | None = None
        # Stage 1: External statistical/neural tagger (spaCy / NLTK)
        if use_external and self.has_external_backend:
            tagged_poses = self.tag_tokens(tokens)
            if idx < len(tagged_poses):
                predicted = _apply_hard_grammar_guards(
                    tokens, idx, tagged_poses[idx], candidate_poses
                )
                if predicted and predicted in candidate_poses:
                    logger.debug(
                        "[英文词性:%s] %r in %r -> %s (候选=%s)",
                        self._backend,
                        word,
                        sentence[:80],
                        predicted,
                        candidate_poses,
                    )
                    result = (predicted, self._backend)

        # Stage 2: Pure dictionary-free builtin syntactic + morphological rules
        if result is None:
            rule_pos = infer_pos_builtin_rules(tokens, idx, word, candidate_poses)
            if rule_pos:
                logger.debug(
                    "[英文词性:builtin] %r in %r -> %s (候选=%s)",
                    word,
                    sentence[:80],
                    rule_pos,
                    candidate_poses,
                )
            result = (rule_pos, "builtin")

        with self._cache_lock:
            self._infer_cache[cache_key] = result
            if len(self._infer_cache) > 128:
                self._infer_cache.popitem(last=False)
        return result

    def lemmatize(
        self,
        word: str,
        *,
        sentence: str = "",
        tokens: list[SentenceToken] | None = None,
        use_external: bool = True,
    ) -> list[str]:
        """Return ordered high-confidence dictionary lookup candidates via spaCy / NLTK WordNet."""
        raw = (word or "").strip()
        if not raw:
            return []
        low = raw.lower()

        # Multi-word phrases (e.g. "took off", "real things") use phrase rules directly
        if " " in raw or not use_external:
            return lemmatize_english_candidates(raw)

        # Preserve exact all-caps acronyms (e.g. "RAC", "NASA", "US") without inflecting them
        if raw.isupper() and len(raw) >= 2:
            return [raw] if raw == low else [raw, low]

        cands: list[str] = []

        def _add(val: str) -> None:
            v = (val or "").strip()
            if v and v not in cands:
                cands.append(v)

        sent_clean = (sentence or "").strip()
        sent_tokens: list[SentenceToken] = []
        target_idx: int | None = None
        if sent_clean:
            sent_tokens = list(tokens) if tokens is not None else tokenize_english_sentence(sent_clean)
            target_idx = _find_target_token_index(sent_tokens, raw, sent_clean)

        # 1) spaCy contextual or standalone lemmatization (pre-tokenized 1:1 Doc alignment)
        if self._backend == "spacy" and self._spacy_nlp is not None:
            try:
                doc_words = [t.surface for t in sent_tokens] if (sent_tokens and target_idx is not None) else [raw]
                idx = target_idx if (sent_tokens and target_idx is not None) else 0
                doc = self._run_spacy_doc(doc_words)
                if doc is not None and idx < len(doc):
                    sp_tok = doc[idx]
                    sp_lemma = (getattr(sp_tok, "lemma_", "") or "").strip().lower()
                    sp_pos = map_tag_to_canonical_pos(
                        getattr(sp_tok, "tag_", "") or getattr(sp_tok, "pos_", "")
                    )
                    if sp_lemma and sp_lemma.isalpha() and sp_lemma != low:
                        if sent_clean and sp_pos == "verb":
                            _add(sp_lemma)
                            _add(raw)
                            _add(low)
                        else:
                            _add(raw)
                            _add(low)
                            _add(sp_lemma)
                        return cands
                    if sp_lemma and sp_lemma == low:
                        _add(raw)
                        _add(low)
                        return cands
            except Exception as exc:
                logger.debug("[英文词元:spacy] 还原异常，回退下一步: %s", exc)

        # 2) NLTK POS Tagger + WordNetLemmatizer
        wnl = self._wordnet_lemmatizer
        if wnl is not None:
            try:
                is_possessive = len(low) > 2 and (low.endswith("'s") or low.endswith("’s"))
                wn_query = low[:-2] if is_possessive else low

                ctx_wn_pos = ""
                if sent_tokens and target_idx is not None and self._nltk_tagger_fn is not None:
                    tagged_poses = self.tag_tokens(sent_tokens)
                    if target_idx < len(tagged_poses):
                        ctx_wn_pos = self._CANONICAL_TO_WORDNET_POS.get(tagged_poses[target_idx], "")

                if ctx_wn_pos and not is_possessive:
                    lemmas = _wordnet_lemmatize_candidates(wnl, wn_query, ctx_wn_pos)
                    if lemmas:
                        if ctx_wn_pos == "v":
                            _add(lemmas[0])
                            _add(raw)
                            _add(low)
                            for extra in lemmas[1:]:
                                _add(extra)
                        else:
                            _add(raw)
                            _add(low)
                            for lemma in lemmas:
                                _add(lemma)
                        return cands

                # Standalone word, possessive, or unchanged under contextual POS
                _add(raw)
                _add(low)
                found_lemma = False
                if is_possessive and wn_query:
                    _add(wn_query)
                    found_lemma = True
                for wn_pos in ("v", "n", "a", "r"):
                    if wn_pos == ctx_wn_pos and not is_possessive:
                        continue
                    lemmas = _wordnet_lemmatize_candidates(wnl, wn_query, wn_pos)
                    if lemmas:
                        for lemma in lemmas:
                            _add(lemma)
                        found_lemma = True
                if found_lemma:
                    return cands
                # WordNet returned unchanged for every POS: fall back to builtin candidates
                for cand in lemmatize_english_candidates(raw):
                    _add(cand)
                return cands
            except Exception as exc:
                logger.debug("[英文词元:wordnet] 还原异常，回退内置规则: %s", exc)

        # 3) Zero-dependency builtin fallback
        return lemmatize_english_candidates(raw)


# ---------------------------------------------------------------------------
# POS-section extraction, contextual ranking & formatting helpers
# ---------------------------------------------------------------------------


def extract_english_pos_sections(entries: list[TermEntry]) -> list[POSSection]:
    """Extract ALL parts of speech and their per-POS definitions via the pluggable parser registry."""
    sections, _audio_refs, _phonetic = parse_term_entries(entries)
    return sections


def infer_english_pos_in_sentence(
    word: str,
    sentence: str,
    candidate_poses: list[str],
    *,
    use_external_tagger: bool = True,
    tagger: EnglishPOSTagger | None = None,
) -> str | None:
    """Infer the most likely POS of ``word`` in ``sentence`` among ``candidate_poses``.

    Completely dictionary-independent: delegates to ``EnglishPOSTagger``
    (spaCy -> NLTK Averaged Perceptron -> builtin morphological & syntactic rules).
    """
    cands = [normalize_english_pos(p) for p in candidate_poses]
    cands = [p for i, p in enumerate(cands) if p and p not in cands[:i]]
    if len(cands) <= 1 or not (sentence or "").strip():
        return cands[0] if cands else None

    tokens = tokenize_english_sentence(sentence)
    active_tagger = tagger if tagger is not None else get_english_pos_tagger()
    pos, _backend = active_tagger.infer_pos(
        word,
        sentence,
        cands,
        tokens=tokens,
        use_external=use_external_tagger,
    )
    return pos


def rank_english_pos_sections(
    sections: list[POSSection],
    *,
    word: str = "",
    sentence: str = "",
    use_external_tagger: bool = True,
    tagger: EnglishPOSTagger | None = None,
) -> list[POSSection]:
    """Reorder English POS sections so the contextual POS matching ``sentence`` appears first."""
    if len(sections) <= 1 or not (sentence or "").strip():
        return list(sections)
    best = infer_english_pos_in_sentence(
        word,
        sentence,
        [s.pos for s in sections],
        use_external_tagger=use_external_tagger,
        tagger=tagger,
    )
    if not best:
        return list(sections)
    return [s for s in sections if s.pos == best] + [s for s in sections if s.pos != best]


def format_english_pos_display(sections: list[POSSection]) -> str:
    """Format all extracted English parts of speech cleanly (e.g. 'adjective · verb')."""
    return " · ".join(sec.pos for sec in sections if sec.pos)


def format_english_sections_summary(
    sections: list[POSSection],
    *,
    max_defs_per_pos: int = 2,
    always_show_pos_prefix: bool = False,
) -> str:
    """Format English POS definitions with POS labels (best-matching POS first)."""
    lines: list[str] = []
    show_pos_prefix = always_show_pos_prefix or len(sections) > 1
    for sec in sections:
        if not sec.definitions:
            continue
        chosen_defs = sec.definitions[:max_defs_per_pos]
        if show_pos_prefix:
            lines.append(f"[{sec.pos}] {chosen_defs[0]}")
            for extra in chosen_defs[1:]:
                lines.append(f"  · {extra}")
        else:
            lines.extend(chosen_defs)
    return "\n".join(lines)


def extract_english_pos_from_entries(
    entries: list[TermEntry],
    *,
    word: str = "",
    sentence: str = "",
    use_external_tagger: bool = True,
    tagger: EnglishPOSTagger | None = None,
    prefer_matched_only: bool = True,
) -> str:
    """Extract English POS from entries.

    - With ``sentence`` context and a confident contextual match (when ``prefer_matched_only=True``):
      returns ONLY the matched POS (e.g. ``'adjective'``) for clean Anki card fields.
    - Without ``sentence`` (single-word lookup) or when no single POS matches:
      returns all extracted POS joined by ``' · '`` (e.g. ``'verb · adjective'``).
    """
    sections = extract_english_pos_sections(entries)
    if not sections:
        return ""
    target_word = word or (entries[0].expression if entries else "")
    if (sentence or "").strip() and len(sections) > 1:
        matched = infer_english_pos_in_sentence(
            target_word,
            sentence,
            [s.pos for s in sections],
            use_external_tagger=use_external_tagger,
            tagger=tagger,
        )
        if matched:
            if prefer_matched_only:
                return matched
            ranked = [s for s in sections if s.pos == matched] + [
                s for s in sections if s.pos != matched
            ]
            return format_english_pos_display(ranked)
    return format_english_pos_display(sections)


def lemmatize_english_with_nlp(
    word: str,
    *,
    sentence: str = "",
    use_external: bool = True,
    tagger: EnglishPOSTagger | None = None,
) -> list[str]:
    """Generate ordered English lemma candidates using spaCy/NLTK WordNet first, then builtin rules."""
    eng = tagger or get_english_pos_tagger()
    return eng.lemmatize(word, sentence=sentence, use_external=use_external)


_DEFAULT_TAGGER: EnglishPOSTagger | None = None
_DEFAULT_TAGGER_LOCK = threading.Lock()


def get_english_pos_tagger() -> EnglishPOSTagger:
    """Return process-wide singleton EnglishPOSTagger (lazy initialized)."""
    global _DEFAULT_TAGGER
    if _DEFAULT_TAGGER is None:
        with _DEFAULT_TAGGER_LOCK:
            if _DEFAULT_TAGGER is None:
                _DEFAULT_TAGGER = EnglishPOSTagger()
    return _DEFAULT_TAGGER


def detect_english_pos_status() -> dict[str, Any]:
    """Return status metadata for Settings UI (matching detect_tokenizer_status())."""
    tagger = get_english_pos_tagger()
    if tagger.backend_name == "spacy":
        name = "spaCy 英文词性标注引擎"
    elif tagger.backend_name == "nltk":
        name = "NLTK 平均感知机词性标注引擎"
    else:
        name = "内置零依赖句法规则（未安装 NLTK / spaCy）"
    return {
        "available": tagger.has_external_backend,
        "backend": tagger.backend_name if tagger.has_external_backend else "none",
        "name": name,
        "detail": tagger.detail,
    }
