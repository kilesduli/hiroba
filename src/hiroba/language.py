"""Language detection (Japanese vs English), English lemmatization, and sentence tokenization."""

from __future__ import annotations

import re
from typing import Literal

from hiroba.dictionaries.parsers import (
    POSSection as EnglishPOSSection,
    normalize_english_pos,
    parse_term_entries,
)
from hiroba.english_pos import EnglishPOSTagger, get_english_pos_tagger
from hiroba.models import SentenceToken, TermEntry, strip_bold_tags

LanguageCode = Literal["ja", "en"]

_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf々ヶヵ]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_EN_TOKEN_RE = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*|[0-9]+|[^\sA-Za-z0-9]+")
_IPA_RE = re.compile(r"/[^/\n]{1,48}/")

_EN_FUNCTION_WORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "nor", "so", "yet", "for",
        "in", "on", "at", "to", "from", "by", "of", "with", "about", "as",
        "into", "like", "through", "after", "over", "between", "out", "against",
        "during", "without", "before", "under", "around", "among",
        "i", "me", "my", "mine", "myself", "you", "your", "yours", "yourself",
        "he", "him", "his", "himself", "she", "her", "hers", "herself",
        "it", "its", "itself", "we", "us", "our", "ours", "ourselves",
        "they", "them", "their", "theirs", "themselves",
        "this", "that", "these", "those", "who", "whom", "whose", "which", "what",
        "is", "am", "are", "was", "were", "be", "been", "being",
        "have", "has", "had", "do", "does", "did",
        "will", "would", "shall", "should", "can", "could", "may", "might", "must",
        "not", "no", "if", "then", "than", "there", "here", "when", "where", "why", "how",
        "all", "any", "both", "each", "few", "more", "most", "other", "some", "such",
        "only", "own", "same", "too", "very", "just",
    }
)

_EN_IRREGULAR_LEMMAS: dict[str, str] = {
    "was": "be", "were": "be", "been": "be", "am": "be", "is": "be", "are": "be",
    "had": "have", "has": "have", "did": "do", "done": "do", "does": "do",
    "went": "go", "gone": "go", "goes": "go",
    "came": "come", "saw": "see", "seen": "see", "took": "take", "taken": "take",
    "made": "make", "got": "get", "gotten": "get", "gave": "give", "given": "give",
    "found": "find", "thought": "think", "told": "tell", "became": "become",
    "showed": "show", "shown": "show", "left": "leave", "felt": "feel",
    "brought": "bring", "began": "begin", "begun": "begin", "kept": "keep",
    "held": "hold", "wrote": "write", "written": "write", "stood": "stand",
    "heard": "hear", "met": "meet", "ran": "run", "paid": "pay", "sat": "sit",
    "spoke": "speak", "spoken": "speak", "lay": "lie", "lain": "lie",
    "led": "lead", "grew": "grow", "grown": "grow", "lost": "lose",
    "fell": "fall", "fallen": "fall", "sent": "send", "built": "build",
    "understood": "understand", "drew": "draw", "drawn": "draw",
    "broke": "break", "broken": "break", "spent": "spend", "rose": "rise", "risen": "rise",
    "drove": "drive", "driven": "drive", "bought": "buy", "wore": "wear", "worn": "wear",
    "chose": "choose", "chosen": "choose", "knew": "know", "known": "know",
    "said": "say", "taught": "teach", "caught": "catch", "won": "win",
    "flew": "fly", "flown": "fly", "forgot": "forget", "forgotten": "forget",
    "ate": "eat", "eaten": "eat", "drank": "drink", "drunk": "drink",
    "sang": "sing", "sung": "sing", "swam": "swim", "swum": "swim",
    "threw": "throw", "thrown": "throw", "blew": "blow", "blown": "blow",
    "children": "child", "men": "man", "women": "woman", "feet": "foot",
    "teeth": "tooth", "mice": "mouse", "people": "person", "better": "good",
    "best": "good", "worse": "bad", "worst": "bad", "further": "far", "farther": "far",
}


def extract_english_pos_sections(entries: list[TermEntry]) -> list[EnglishPOSSection]:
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
    sections: list[EnglishPOSSection],
    *,
    word: str = "",
    sentence: str = "",
    use_external_tagger: bool = True,
    tagger: EnglishPOSTagger | None = None,
) -> list[EnglishPOSSection]:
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
    ordered = [s for s in sections if s.pos == best] + [s for s in sections if s.pos != best]
    return ordered


def format_english_pos_display(sections: list[EnglishPOSSection]) -> str:
    """Format all extracted English parts of speech cleanly (e.g. 'adjective · verb')."""
    return " · ".join(sec.pos for sec in sections if sec.pos)


def format_english_sections_summary(
    sections: list[EnglishPOSSection],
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


def detect_language(text: str, default: LanguageCode = "ja") -> LanguageCode:
    """Auto-detect whether ``text`` is Japanese ('ja') or English ('en').

    Rules:
    - Any Hiragana/Katakana immediately identifies Japanese.
    - Any CJK ideograph identifies Japanese unless Latin letters overwhelmingly dominate
      (e.g., an English sentence quoting a single Chinese/Japanese term).
    - Pure/predominant ASCII Latin text identifies English.
    - Symbols/digits only fall back to ``default``.
    """
    cleaned = strip_bold_tags(text or "").strip()
    if not cleaned:
        return default

    kana_count = len(_KANA_RE.findall(cleaned))
    if kana_count > 0:
        return "ja"

    cjk_count = len(_CJK_RE.findall(cleaned))
    latin_count = len(_LATIN_RE.findall(cleaned))

    if cjk_count > 0:
        # Pure kanji word like 中国人 / 学生 -> Japanese; English sentence with >= 3x Latin letters -> English
        if latin_count >= max(8, cjk_count * 4):
            return "en"
        return "ja"

    if latin_count > 0:
        return "en"

    return default


def is_english_sentence(text: str) -> bool:
    """Return True if English ``text`` is a sentence/clause rather than a word or short phrase."""
    cleaned = strip_bold_tags(text or "").strip()
    if not cleaned:
        return False
    if "\n" in cleaned:
        return True
    words = re.findall(r"[A-Za-z]+(?:['’-][A-Za-z]+)*", cleaned)
    if len(words) >= 4:
        return True
    # Sentence-ending punctuation with at least 2 words (avoid abbreviations like "e.g." / "Dr.")
    if len(words) >= 2 and re.search(r"[.!?]\s*$", cleaned):
        return True
    if "," in cleaned and len(words) >= 3:
        return True
    return False


def lemmatize_english_candidates(word: str) -> list[str]:
    """Generate ordered dictionary lookup candidates for an English word (surface + lemma)."""
    raw = (word or "").strip()
    if not raw:
        return []
    low = raw.lower()
    cands: list[str] = []

    def _add(w: str) -> None:
        if w and w not in cands:
            cands.append(w)

    _add(raw)
    _add(low)

    if low in _EN_IRREGULAR_LEMMAS:
        _add(_EN_IRREGULAR_LEMMAS[low])

    # Strip possessive 's
    if low.endswith("'s") or low.endswith("’s"):
        _add(low[:-2])

    # Inflection rules (ordered most specific -> general)
    if len(low) > 4 and low.endswith("ies"):
        _add(low[:-3] + "y")
    if len(low) > 4 and low.endswith("ied"):
        _add(low[:-3] + "y")
    if len(low) > 4 and low.endswith("ves"):
        _add(low[:-3] + "f")
        _add(low[:-3] + "fe")
    if len(low) > 3 and low.endswith("es"):
        _add(low[:-2])
        _add(low[:-1])
    if len(low) > 2 and low.endswith("s") and not low.endswith("ss"):
        _add(low[:-1])
    if len(low) > 4 and low.endswith("ing"):
        stem = low[:-3]
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            _add(stem[:-1])
        # English CVC silent-e preference (e.g. making -> make, hoping -> hope, caring -> care)
        if re.search(r"[aeiou][^aeiouwxy]$", stem):
            _add(stem + "e")
            _add(stem)
        else:
            _add(stem)
            _add(stem + "e")
    if len(low) > 3 and low.endswith("ed"):
        stem = low[:-2]
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            _add(stem[:-1])
        # English CVC silent-e preference (e.g. raced -> race, cared -> care, used -> use)
        if re.search(r"[aeiou][^aeiouwxy]$", stem):
            _add(stem + "e")
            _add(stem)
        else:
            _add(stem)
            _add(stem + "e")
    if len(low) > 4 and low.endswith("er"):
        stem = low[:-2]
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            _add(stem[:-1])
        if re.search(r"[aeiou][^aeiouwxy]$", stem):
            _add(stem + "e")
            _add(stem)
        else:
            _add(stem)
            _add(stem + "e")
    if len(low) > 5 and low.endswith("est"):
        stem = low[:-3]
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            _add(stem[:-1])
        if re.search(r"[aeiou][^aeiouwxy]$", stem):
            _add(stem + "e")
            _add(stem)
        else:
            _add(stem)
            _add(stem + "e")

    return cands


def primary_english_lemma(word: str) -> str:
    """Return the best dictionary base form guess for a single English word token."""
    raw = (word or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _EN_IRREGULAR_LEMMAS:
        return _EN_IRREGULAR_LEMMAS[low]
    if low.endswith("'s") or low.endswith("’s"):
        return low[:-2]
    if len(low) > 4 and low.endswith("ies"):
        return low[:-3] + "y"
    if len(low) > 4 and low.endswith("ied"):
        return low[:-3] + "y"
    if len(low) > 4 and low.endswith("ing"):
        stem = low[:-3]
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            return stem[:-1]
        return stem
    if len(low) > 4 and low.endswith("ed"):
        stem = low[:-2]
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            return stem[:-1]
        return stem
    if len(low) > 3 and low.endswith("s") and not low.endswith(("ss", "us", "is")):
        return low[:-1]
    return low


def tokenize_english_sentence(sentence: str) -> list[SentenceToken]:
    """Split an English sentence into clickable SentenceToken chips with exact character spans."""
    plain = strip_bold_tags(sentence or "")
    if not plain.strip():
        return []

    tokens: list[SentenceToken] = []
    for match in _EN_TOKEN_RE.finditer(plain):
        surf = match.group(0)
        start, end = match.start(), match.end()
        is_word = bool(_LATIN_RE.search(surf))
        is_num = surf.isdigit()
        is_punct = not is_word and not is_num
        low = surf.lower()
        is_content = is_word and (low not in _EN_FUNCTION_WORDS)
        base = primary_english_lemma(surf) if is_word else surf
        tokens.append(
            SentenceToken(
                surface=surf,
                base_form=base,
                reading="",
                pos="word" if is_content else ("func" if is_word else "punct"),
                start=start,
                end=end,
                is_content_word=is_content,
                is_punctuation=is_punct,
            )
        )
    return tokens


def extract_english_ipa_from_text(lines: list[str]) -> str:
    """Extract clean UK/US IPA transcription from dictionary text lines (e.g. OALDPE / LDOCE5++)."""
    ipas: list[str] = []
    for line in lines[:8]:
        for m in _IPA_RE.finditer(line or ""):
            val = m.group(0).strip()
            # Filter out slash-separated English words like /door/ or /floor/
            if not any(ch in val for ch in "ˈˌːəɪʊɔæɑɜʌŋθðʃʒɒɛ"):
                continue
            if val not in ipas:
                ipas.append(val)
        if len(ipas) >= 2:
            break
    if not ipas:
        return ""
    if len(ipas) == 1:
        return ipas[0]
    if ipas[0] == ipas[1]:
        return ipas[0]
    # Handle LDOCE5++ style "/ˈstjuːdənt $ ˈstuː-/" already containing both
    if "$" in ipas[0]:
        return ipas[0]
    return f"UK {ipas[0]} · US {ipas[1]}"


_DICT_LANG_VALUES = frozenset({"ja", "en", "all"})

_DICT_JA_CJK_HINTS = (
    "日中",
    "日汉",
    "日漢",
    "和英",
    "日英",
    "国語",
    "国语",
    "國語",
    "大辞林",
    "大辞泉",
    "広辞苑",
    "广辞苑",
    "明鏡",
    "明镜",
    "新明解",
    "小学館",
    "小学馆",
    "三省堂",
    "岩波",
    "旺文社",
    "角川",
    "日本語",
    "日语",
    "日文",
)
_DICT_JA_ASCII_RE = re.compile(
    r"\b(?:jmdict|jitendex|kanjidic|jpdb|bccwj|nhk|ojad|japanese|yomichan|yomitan|kanken|wadoku)\b",
    re.IGNORECASE,
)

_DICT_EN_CJK_HINTS = (
    "英汉",
    "英漢",
    "英英",
    "英和",
    "牛津",
    "朗文",
    "柯林斯",
    "剑桥",
    "劍橋",
    "韦氏",
    "韋氏",
    "麦克米伦",
    "麦克米兰",
    "英语",
    "英語",
    "英文",
)
_DICT_EN_ASCII_RE = re.compile(
    r"\b(?:oald\w*|ldoce\w*|oxford|longman|collins|cambridge|merriam|webster|macmillan|"
    r"american\s+heritage|ahd|ode|cobuild|cald\w*|en[-_ ]?cn|en[-_ ]?en|en[-_ ]?zh|english)\b",
    re.IGNORECASE,
)


def _matches_ja_dict_hint(text: str) -> bool:
    return any(tok in text for tok in _DICT_JA_CJK_HINTS) or bool(_DICT_JA_ASCII_RE.search(text))


def _matches_en_dict_hint(text: str) -> bool:
    return any(tok in text for tok in _DICT_EN_CJK_HINTS) or bool(_DICT_EN_ASCII_RE.search(text))


def normalize_dictionary_language(lang: str | None) -> str:
    """Normalize a dictionary language tag to ``'ja'``, ``'en'``, or ``'all'``."""
    raw = (lang or "").strip().lower()
    if raw in _DICT_LANG_VALUES:
        return raw
    if raw in ("jp", "jpn", "japanese", "日", "日语", "日文"):
        return "ja"
    if raw in ("eng", "english", "英", "英语", "英文"):
        return "en"
    return "all"


def infer_dictionary_language(
    title: str = "",
    *,
    description: str = "",
    source_path: str = "",
    source_type: str = "yomitan",
    sample_expressions: list[str] | None = None,
) -> str:
    """Infer whether a dictionary is Japanese (``'ja'``), English (``'en'``), or universal (``'all'``)."""
    haystack_primary = f"{title} {source_path}"
    haystack_full = f"{title} {source_path} {description[:400]}"

    ja_primary = _matches_ja_dict_hint(haystack_primary)
    en_primary = _matches_en_dict_hint(haystack_primary)
    if ja_primary and not en_primary:
        return "ja"
    if en_primary and not ja_primary:
        return "en"

    # Disambiguate cases where title+path matched neither or both using sample headwords
    if sample_expressions:
        ja_cnt = 0
        en_cnt = 0
        for expr in sample_expressions[:80]:
            s = (expr or "").strip()
            if not s:
                continue
            if _KANA_RE.search(s) or _CJK_RE.search(s):
                ja_cnt += 1
            elif _LATIN_RE.search(s):
                en_cnt += 1
        total = ja_cnt + en_cnt
        if total >= 5:
            if ja_cnt / total >= 0.65:
                return "ja"
            if en_cnt / total >= 0.75:
                return "en"

    ja_full = _matches_ja_dict_hint(haystack_full)
    en_full = _matches_en_dict_hint(haystack_full)
    if ja_full and not en_full:
        return "ja"
    if en_full and not ja_full:
        return "en"

    return "all"
