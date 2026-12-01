"""Language detection (Japanese vs English), English lemmatization, and sentence tokenization."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Literal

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

_EN_POS_CANONICAL_MAP: dict[str, str] = {
    "n": "noun",
    "n.": "noun",
    "noun": "noun",
    "v": "verb",
    "v.": "verb",
    "vt": "verb",
    "vt.": "verb",
    "vi": "verb",
    "vi.": "verb",
    "verb": "verb",
    "adj": "adjective",
    "adj.": "adjective",
    "adjective": "adjective",
    "adv": "adverb",
    "adv.": "adverb",
    "adverb": "adverb",
    "prep": "preposition",
    "prep.": "preposition",
    "preposition": "preposition",
    "conj": "conjunction",
    "conj.": "conjunction",
    "conjunction": "conjunction",
    "pron": "pronoun",
    "pron.": "pronoun",
    "pronoun": "pronoun",
    "interj": "interjection",
    "interj.": "interjection",
    "interjection": "interjection",
    "exclamation": "interjection",
    "det": "determiner",
    "det.": "determiner",
    "determiner": "determiner",
    "phrasal verb": "phrasal verb",
    "idiom": "idiom",
    "auxiliary verb": "auxiliary verb",
    "modal verb": "modal verb",
}

_OALD_ENTRY_SPLIT_RE = re.compile(r'(?=<div\s+class="entry")', re.IGNORECASE)
_OALD_POS_RE = re.compile(r'<span\s+class="pos"[^>]*>\s*([^<]+?)\s*</span>', re.IGNORECASE)
_OALD_DEF_RE = re.compile(
    r'<span\s+class="def"[^>]*>.*?</span>(?:\s*<deft[^>]*>.*?</deft>)?',
    re.IGNORECASE | re.DOTALL,
)
_LDOCE_POS_SPLIT_RE = re.compile(r'(?=<span\s+class="lm5pp_POS")', re.IGNORECASE)
_LDOCE_POS_HEAD_RE = re.compile(
    r'<span\s+class="lm5pp_POS"[^>]*>(.*?)(?:</span>\s*</span>|</span>)',
    re.IGNORECASE | re.DOTALL,
)
_LDOCE_PORTRAIT_RE = re.compile(r'<span\s+class="portrait"[^>]*>.*?</span>', re.IGNORECASE | re.DOTALL)
_LDOCE_DEF_RE = re.compile(
    r'<span\s+class="DEF\b[^"]*"[^>]*>.*?(?=<a\s+class="speaker|<span\s+class="(?:EXAMPLE|EXA|GRAM|COLLO|PROPFORM)|<div\s+class="(?:Subsense|Sense|newline)|$)',
    re.IGNORECASE | re.DOTALL,
)
_GENERIC_POS_TAG_RE = re.compile(
    r'<span\s+class="([^"]*\bpos\b[^"]*)"[^>]*>\s*([^<]+?)\s*</span>',
    re.IGNORECASE,
)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")


@dataclass
class EnglishPOSSection:
    """One part-of-speech section extracted from English dictionary entries."""

    pos: str
    definitions: list[str] = field(default_factory=list)
    dictionary: str = ""


def normalize_english_pos(raw: str) -> str:
    """Normalize a raw POS label (e.g. 'adj.', 'adjective') to a canonical English POS."""
    cleaned = re.sub(r"\s+", " ", (raw or "").strip().lower()).strip("()[].,;:")
    if not cleaned:
        return ""
    if cleaned in _EN_POS_CANONICAL_MAP:
        return _EN_POS_CANONICAL_MAP[cleaned]
    # Handle compound tags like "transitive verb" / "modal verb" / "adjective [only before noun]"
    for kw in (
        "phrasal verb",
        "modal verb",
        "auxiliary verb",
        "adjective",
        "adverb",
        "preposition",
        "conjunction",
        "interjection",
        "determiner",
        "pronoun",
        "noun",
        "verb",
        "idiom",
    ):
        if re.search(rf"\b{re.escape(kw)}\b", cleaned):
            return kw
    return ""


def _clean_html_fragment_text(raw_html: str) -> str:
    txt = _HTML_TAG_STRIP_RE.sub(" ", raw_html or "")
    txt = html.unescape(txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def extract_english_pos_sections(entries: list[TermEntry]) -> list[EnglishPOSSection]:
    """Extract ALL parts of speech and their per-POS definitions from English dictionary entries.

    Supports OALDPE MDX, LDOCE5++ MDX, Yomitan English dictionaries, and plain-text entries.
    """
    sections_by_pos: dict[str, EnglishPOSSection] = {}
    order: list[str] = []

    def _add_section(pos_raw: str, defs: list[str], dictionary: str) -> None:
        pos = normalize_english_pos(pos_raw)
        if not pos:
            return
        if pos not in sections_by_pos:
            sections_by_pos[pos] = EnglishPOSSection(pos=pos, definitions=[], dictionary=dictionary)
            order.append(pos)
        sec = sections_by_pos[pos]
        for d in defs:
            d_clean = re.sub(r"\s+", " ", (d or "").strip())
            if not d_clean:
                continue
            if d_clean not in sec.definitions and len(sec.definitions) < 4:
                sec.definitions.append(d_clean)

    for entry in entries[:6]:
        g_html = entry.glossary_html or ""
        dict_name = entry.dictionary or ""
        found_structured_html = False

        # 1) OALDPE MDX structure: multiple <div class="entry"> sections each with <span class="pos">
        if '<div class="entry"' in g_html:
            parts = _OALD_ENTRY_SPLIT_RE.split(g_html)
            for chunk in parts[1:]:
                pm = _OALD_POS_RE.search(chunk)
                if not pm:
                    continue
                found_structured_html = True
                raw_defs = _OALD_DEF_RE.findall(chunk)
                defs = [_clean_html_fragment_text(d) for d in raw_defs[:4]]
                _add_section(pm.group(1), defs, dict_name)

        # 2) LDOCE5++ MDX structure: <span class="lm5pp_POS"> sections with <span class="DEF ...">
        if not found_structured_html and "lm5pp_POS" in g_html:
            parts = _LDOCE_POS_SPLIT_RE.split(g_html)
            for chunk in parts[1:]:
                pm = _LDOCE_POS_HEAD_RE.search(chunk)
                if not pm:
                    continue
                pos_html = _LDOCE_PORTRAIT_RE.sub("", pm.group(1))
                pos_txt = _clean_html_fragment_text(pos_html)
                if not normalize_english_pos(pos_txt):
                    continue
                found_structured_html = True
                raw_defs = _LDOCE_DEF_RE.findall(chunk)
                defs = [_clean_html_fragment_text(d) for d in raw_defs[:4]]
                _add_section(pos_txt, defs, dict_name)

        # 3) Generic HTML <span class="pos"> (skip Word Family "newfamily" badges!)
        if not found_structured_html and g_html:
            for m in _GENERIC_POS_TAG_RE.finditer(g_html):
                cls_attr = m.group(1).lower()
                if "newfamily" in cls_attr or "wordfam" in cls_attr:
                    continue
                _add_section(m.group(2), [], dict_name)

        # 4) Definition tags (Yomitan format)
        for tag in entry.definition_tags:
            pos = normalize_english_pos(tag)
            if pos:
                _add_section(pos, [], dict_name)

        # 5) Plain-text glossary_text fallback (scan ALL lines, not just [:5])
        if not found_structured_html:
            for line in entry.glossary_text:
                s = (line or "").strip()
                if not s or len(s) > 95:
                    continue
                sl = s.lower()
                if sl.startswith(("word family", "related topics:")):
                    continue
                if sl in _EN_POS_CANONICAL_MAP:
                    _add_section(sl, [], dict_name)
                elif any(
                    re.search(rf"\b{kw}\b", sl)
                    for kw in ("phrasal verb", "noun", "verb", "adjective", "adverb", "preposition", "conjunction")
                ) and ("/" in s or "[" in s or "●" in s):
                    for kw in ("phrasal verb", "adjective", "adverb", "preposition", "conjunction", "noun", "verb"):
                        if re.search(rf"\b{kw}\b", sl):
                            _add_section(kw, [], dict_name)
                            break

    return [sections_by_pos[p] for p in order]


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
) -> str:
    """Format multi-POS English definitions with POS labels (best-matching POS first)."""
    lines: list[str] = []
    show_pos_prefix = len(sections) > 1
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
) -> str:
    """Extract ALL parts of speech from English entries, ranking sentence-matched POS first."""
    sections = extract_english_pos_sections(entries)
    if not sections:
        return ""
    ranked = rank_english_pos_sections(
        sections,
        word=word or (entries[0].expression if entries else ""),
        sentence=sentence,
        use_external_tagger=use_external_tagger,
        tagger=tagger,
    )
    return format_english_pos_display(ranked)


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
        _add(stem)
        _add(stem + "e")
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            _add(stem[:-1])
    if len(low) > 3 and low.endswith("ed"):
        stem = low[:-2]
        _add(stem)
        _add(stem + "e")
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            _add(stem[:-1])
    if len(low) > 4 and low.endswith("er"):
        stem = low[:-2]
        _add(stem)
        _add(stem + "e")
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            _add(stem[:-1])
    if len(low) > 5 and low.endswith("est"):
        stem = low[:-3]
        _add(stem)
        _add(stem + "e")
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            _add(stem[:-1])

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
