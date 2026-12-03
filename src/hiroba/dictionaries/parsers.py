"""Extensible dictionary entry parsers for MDX (OALDPE, LDOCE5++, generic HTML) and Yomitan.

Decouples dictionary-specific HTML/text conventions from Hiroba's core UI, bridge, and
language modules. Both desktop UI and browser extension consume ``parse_term_entry()``
so definitions, parts of speech, phonetics, and local MDD audio links stay 100% consistent.
"""

from __future__ import annotations

import html
from html.parser import HTMLParser
import re
import threading
from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import dataclass, field

from hiroba.models import TermEntry

_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_IPA_RE = re.compile(r"/[^/\n]{1,48}/")
_SOUND_URI_RE = re.compile(r"""sound://[^\s"'<>)]+""", re.IGNORECASE)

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

_NOISE_LINE_PREFIXES = (
    "word family",
    "related topics:",
    "opal ",
    "oxford ",
    "verb forms",
    "present simple",
    "past simple",
    "past participle",
    "-ing form",
    "see also",
    "extra examples",
    "more like this",
    "collocations",
)


@dataclass
class POSSection:
    """One part-of-speech section extracted from a dictionary entry."""

    pos: str
    definitions: list[str] = field(default_factory=list)
    dictionary: str = ""


@dataclass
class AudioRef:
    """Reference to an audio clip embedded in a dictionary entry (e.g. ``sound://...``)."""

    uri: str
    accent: str = ""  # "us" | "gb" | ""
    dictionary: str = ""
    is_headword: bool = True


@dataclass
class ParsedEntry:
    """Normalized representation produced by any ``DictionaryEntryParser``."""

    phonetic: str = ""
    sections: list[POSSection] = field(default_factory=list)
    audio_refs: list[AudioRef] = field(default_factory=list)
    clean_lines: list[str] = field(default_factory=list)
    parser_name: str = ""


def normalize_english_pos(raw: str) -> str:
    """Normalize a raw POS label (e.g. 'adj.', 'adjective') to a canonical English POS."""
    cleaned = re.sub(r"\s+", " ", (raw or "").strip().lower()).strip("()[].,;:")
    if not cleaned:
        return ""
    if cleaned in _EN_POS_CANONICAL_MAP:
        return _EN_POS_CANONICAL_MAP[cleaned]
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


def clean_html_fragment(raw_html: str) -> str:
    txt = _HTML_TAG_STRIP_RE.sub(" ", raw_html or "")
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def filter_clean_plain_lines(lines: list[str], expression: str = "") -> list[str]:
    """Strip common dictionary navigation/header chrome from plain glossary lines."""
    expr_low = (expression or "").strip().lower()
    out: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        s = re.sub(r"\s+", " ", (raw or "").strip())
        if not s:
            continue
        sl = s.lower()
        if sl == expr_low:
            continue
        if sl in _EN_POS_CANONICAL_MAP:
            continue
        if s.startswith("/") and s.endswith("/") and len(s) <= 48:
            continue
        if sl.startswith(_NOISE_LINE_PREFIXES) or s.isdigit():
            continue
        if re.fullmatch(r"(?:verb|noun|adjective|adverb|all)+", sl):
            continue
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _extract_ipa_from_entry(entry: TermEntry) -> str:
    if entry.reading and "/" in entry.reading:
        m = _IPA_RE.search(entry.reading)
        if m:
            return m.group(0)
    for line in entry.glossary_text[:8]:
        m = _IPA_RE.search(line or "")
        if m:
            return m.group(0)
    if entry.glossary_html:
        m = _IPA_RE.search(clean_html_fragment(entry.glossary_html[:2000]))
        if m:
            return m.group(0)
    return ""


def _infer_accent(uri: str) -> str:
    low = uri.lower()
    if any(tok in low for tok in ("__us_", "_us_", "ameprons", "/us/", "us_pron")):
        return "us"
    if any(tok in low for tok in ("__gb_", "_gb_", "__uk_", "breprons", "/uk/", "/gb/")):
        return "gb"
    return ""


class DictionaryEntryParser(ABC):
    """Base interface for dictionary-specific or generic entry parsers."""

    name: str = "base"
    priority: int = 100

    @abstractmethod
    def matches(self, entry: TermEntry) -> bool:
        """Return True if this parser handles ``entry``."""

    @abstractmethod
    def parse(self, entry: TermEntry) -> ParsedEntry:
        """Parse ``entry`` into normalized ``ParsedEntry`` data."""


_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


class _OaldpeDefExtractor(HTMLParser):
    """Extract `<span class="def">` text (including nested `<span>` and trailing `<deft>`) cleanly."""

    _DEFT_SPAN_CLASSES = frozenset({"deft", "chn", "def_cn"})

    def __init__(self, limit: int = 4) -> None:
        super().__init__(convert_charrefs=True)
        self._limit = limit
        self.defs: list[str] = []
        self._span_depth = 0
        self._in_def = False
        self._expect_deft = False
        self._in_deft = False
        self._deft_tag = ""
        self._deft_depth = 0
        self._in_bare_cjk = False
        self._buf: list[str] = []

    def _flush_def(self) -> None:
        txt = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        self._buf = []
        self._expect_deft = False
        self._in_deft = False
        self._deft_tag = ""
        self._deft_depth = 0
        self._in_bare_cjk = False
        if txt and txt not in self.defs and len(self.defs) < self._limit:
            self.defs.append(txt)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if len(self.defs) >= self._limit:
            return
        t = tag.lower()
        if self._in_bare_cjk:
            self._flush_def()
            if len(self.defs) >= self._limit:
                return
        if self._in_deft:
            if t == self._deft_tag:
                self._deft_depth += 1
            return
        if self._expect_deft:
            if t in ("deft", "chn"):
                self._expect_deft = False
                self._in_deft = True
                self._deft_tag = t
                self._deft_depth = 1
                self._buf.append(" ")
                return
            if t == "span":
                cls_tokens = set()
                for k, v in attrs:
                    if k.lower() == "class" and v:
                        cls_tokens = set(v.split())
                        break
                if cls_tokens & self._DEFT_SPAN_CLASSES:
                    self._expect_deft = False
                    self._in_deft = True
                    self._deft_tag = "span"
                    self._deft_depth = 1
                    self._buf.append(" ")
                    return
            self._flush_def()
            if len(self.defs) >= self._limit:
                return
        if self._in_def:
            if t == "span":
                self._span_depth += 1
            return
        if t == "span":
            cls = ""
            for k, v in attrs:
                if k.lower() == "class" and v:
                    cls = v
                    break
            if "def" in cls.split():
                self._in_def = True
                self._span_depth = 1
                self._buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_bare_cjk:
            self._flush_def()
            return
        if self._in_deft and t == self._deft_tag:
            self._deft_depth -= 1
            if self._deft_depth <= 0:
                self._flush_def()
            return
        if self._expect_deft:
            self._flush_def()
            return
        if self._in_def and t == "span":
            self._span_depth -= 1
            if self._span_depth <= 0:
                self._in_def = False
                self._expect_deft = True

    def handle_data(self, data: str) -> None:
        if self._in_def or self._in_deft or self._in_bare_cjk:
            self._buf.append(data)
        elif self._expect_deft and data.strip():
            if _CJK_CHAR_RE.search(data):
                self._expect_deft = False
                self._in_bare_cjk = True
                self._buf.append(" ")
                self._buf.append(data)
            else:
                self._flush_def()

    def finish(self) -> list[str]:
        if self._buf:
            self._flush_def()
        return self.defs


class OaldpeEntryParser(DictionaryEntryParser):
    """Parser for Oxford Advanced Learner's Dictionary (OALDPE) MDX HTML entries."""

    name = "oaldpe"
    priority = 10

    _ENTRY_SPLIT_RE = re.compile(r'(?=<div\s+class="entry")', re.IGNORECASE)
    _POS_RE = re.compile(r'<span\s+class="pos"[^>]*>\s*([^<]+?)\s*</span>', re.IGNORECASE)

    def matches(self, entry: TermEntry) -> bool:
        g_html = entry.glossary_html or ""
        return '<div class="entry"' in g_html and 'class="pos"' in g_html

    def parse(self, entry: TermEntry) -> ParsedEntry:
        g_html = entry.glossary_html or ""
        dict_name = entry.dictionary or ""
        sections_by_pos: dict[str, POSSection] = {}
        order: list[str] = []

        for chunk in self._ENTRY_SPLIT_RE.split(g_html)[1:]:
            pm = self._POS_RE.search(chunk)
            if not pm:
                continue
            pos = normalize_english_pos(pm.group(1))
            if not pos:
                continue
            if pos not in sections_by_pos:
                sections_by_pos[pos] = POSSection(pos=pos, definitions=[], dictionary=dict_name)
                order.append(pos)
            sec = sections_by_pos[pos]
            extractor = _OaldpeDefExtractor(limit=30)
            extractor.feed(chunk)
            extractor.close()
            for d_clean in extractor.finish():
                if d_clean and d_clean not in sec.definitions and len(sec.definitions) < 30:
                    sec.definitions.append(d_clean)

        audio_refs = self._extract_audio_refs(g_html, entry.expression, dict_name)
        return ParsedEntry(
            phonetic=_extract_ipa_from_entry(entry),
            sections=[sections_by_pos[p] for p in order],
            audio_refs=audio_refs,
            clean_lines=filter_clean_plain_lines(entry.glossary_text, entry.expression),
            parser_name=self.name,
        )

    @staticmethod
    def _extract_audio_refs(g_html: str, expression: str, dict_name: str) -> list[AudioRef]:
        expr_stem = re.sub(r"[^a-z0-9]+", "_", (expression or "").strip().lower()).strip("_")
        seen: set[str] = set()
        headword_refs: list[AudioRef] = []
        other_refs: list[AudioRef] = []
        for uri in _SOUND_URI_RE.findall(g_html):
            if uri in seen:
                continue
            seen.add(uri)
            low = uri.lower()
            if "#_" in low or "_gbs_" in low or "_uss_" in low:
                continue  # skip full example sentence clips when choosing word audio
            accent = _infer_accent(uri)
            is_hw = bool(expr_stem and (f"//{expr_stem}__" in low or f"/{expr_stem}__" in low))
            ref = AudioRef(uri=uri, accent=accent, dictionary=dict_name, is_headword=is_hw)
            if is_hw:
                headword_refs.append(ref)
            else:
                other_refs.append(ref)

        # Prefer US then GB headword pronunciation
        headword_refs.sort(key=lambda r: (0 if r.accent == "us" else (1 if r.accent == "gb" else 2)))
        return (headword_refs + other_refs)[:6]


class LdoceEntryParser(DictionaryEntryParser):
    """Parser for Longman Dictionary of Contemporary English (LDOCE5++) MDX HTML entries."""

    name = "ldoce"
    priority = 20

    _POS_SPLIT_RE = re.compile(r'(?=<span\s+class="lm5pp_POS")', re.IGNORECASE)
    _POS_HEAD_RE = re.compile(
        r'<span\s+class="lm5pp_POS"[^>]*>(.*?)(?:</span>\s*</span>|</span>)',
        re.IGNORECASE | re.DOTALL,
    )
    _PORTRAIT_RE = re.compile(r'<span\s+class="portrait"[^>]*>.*?</span>', re.IGNORECASE | re.DOTALL)
    _DEF_RE = re.compile(
        r'<span\s+class="DEF\b[^"]*"[^>]*>.*?(?=<a\s+class="speaker|<span\s+class="(?:EXAMPLE|EXA|GRAM|COLLO|PROPFORM|THES|SIGNPOST|FREQ|ACTIV)|<div\s+class="(?:Subsense|Sense|newline|ThesBox|ColloBox|SpokenSect|F2NBox)|$)',
        re.IGNORECASE | re.DOTALL,
    )

    def matches(self, entry: TermEntry) -> bool:
        g_html = entry.glossary_html or ""
        return "lm5pp_POS" in g_html or "LDOCE_switch_lang" in g_html

    def parse(self, entry: TermEntry) -> ParsedEntry:
        g_html = entry.glossary_html or ""
        dict_name = entry.dictionary or ""
        sections_by_pos: dict[str, POSSection] = {}
        order: list[str] = []

        for chunk in self._POS_SPLIT_RE.split(g_html)[1:]:
            pm = self._POS_HEAD_RE.search(chunk)
            if not pm:
                continue
            pos_html = self._PORTRAIT_RE.sub("", pm.group(1))
            pos = normalize_english_pos(clean_html_fragment(pos_html))
            if not pos:
                continue
            if pos not in sections_by_pos:
                sections_by_pos[pos] = POSSection(pos=pos, definitions=[], dictionary=dict_name)
                order.append(pos)
            sec = sections_by_pos[pos]
            for raw_def in self._DEF_RE.findall(chunk)[:30]:
                d_clean = clean_html_fragment(raw_def)
                if d_clean and d_clean not in sec.definitions and len(sec.definitions) < 30:
                    sec.definitions.append(d_clean)

        audio_refs = self._extract_audio_refs(g_html, dict_name)
        return ParsedEntry(
            phonetic=_extract_ipa_from_entry(entry),
            sections=[sections_by_pos[p] for p in order],
            audio_refs=audio_refs,
            clean_lines=filter_clean_plain_lines(entry.glossary_text, entry.expression),
            parser_name=self.name,
        )

    @staticmethod
    def _extract_audio_refs(g_html: str, dict_name: str) -> list[AudioRef]:
        seen: set[str] = set()
        refs: list[AudioRef] = []
        for uri in _SOUND_URI_RE.findall(g_html):
            if uri in seen:
                continue
            seen.add(uri)
            low = uri.lower()
            if "exaprons" in low or "sfx" in low:
                continue  # skip example sentence audio
            accent = _infer_accent(uri)
            is_hw = "ameprons" in low or "breprons" in low
            refs.append(AudioRef(uri=uri, accent=accent, dictionary=dict_name, is_headword=is_hw))
        refs.sort(key=lambda r: (0 if r.is_headword else 1, 0 if r.accent == "us" else (1 if r.accent == "gb" else 2)))
        return refs[:6]


class YomitanEntryParser(DictionaryEntryParser):
    """Parser for Yomitan JSON/structured entries (no MDX HTML wrapper)."""

    name = "yomitan"
    priority = 30

    def matches(self, entry: TermEntry) -> bool:
        g_html = entry.glossary_html or ""
        return not g_html.lstrip().startswith('<div class="mdx-entry"')

    def parse(self, entry: TermEntry) -> ParsedEntry:
        dict_name = entry.dictionary or ""
        sections_by_pos: dict[str, POSSection] = {}
        order: list[str] = []

        def _add(pos_raw: str) -> None:
            pos = normalize_english_pos(pos_raw)
            if pos and pos not in sections_by_pos:
                sections_by_pos[pos] = POSSection(pos=pos, definitions=[], dictionary=dict_name)
                order.append(pos)

        for tag in entry.definition_tags:
            _add(tag)

        if not order:
            for line in entry.glossary_text:
                s = (line or "").strip()
                if not s or len(s) > 95:
                    continue
                sl = s.lower()
                if sl.startswith(("word family", "related topics:")):
                    continue
                if sl in _EN_POS_CANONICAL_MAP:
                    _add(sl)
                elif any(
                    re.search(rf"\b{kw}\b", sl)
                    for kw in ("phrasal verb", "noun", "verb", "adjective", "adverb", "preposition", "conjunction")
                ) and ("/" in s or "[" in s or "●" in s):
                    for kw in ("phrasal verb", "adjective", "adverb", "preposition", "conjunction", "noun", "verb"):
                        if re.search(rf"\b{kw}\b", sl):
                            _add(kw)
                            break

        clean_lines = filter_clean_plain_lines(entry.glossary_text, entry.expression)
        raw_lines = [g.strip() for g in entry.glossary_text if g and g.strip()]
        if len(order) == 1 and clean_lines:
            sections_by_pos[order[0]].definitions.extend(clean_lines[:4])
        return ParsedEntry(
            phonetic=_extract_ipa_from_entry(entry),
            sections=[sections_by_pos[p] for p in order],
            audio_refs=[],
            clean_lines=clean_lines or raw_lines,
            parser_name=self.name,
        )


class GenericHtmlEntryParser(DictionaryEntryParser):
    """Universal fallback parser for any other MDX/HTML dictionary without hardcoding its name."""

    name = "generic_html"
    priority = 100

    _GENERIC_POS_TAG_RE = re.compile(
        r'<span\s+class="([^"]*\bpos\b[^"]*)"[^>]*>\s*([^<]+?)\s*</span>',
        re.IGNORECASE,
    )

    def matches(self, entry: TermEntry) -> bool:
        return True

    def parse(self, entry: TermEntry) -> ParsedEntry:
        g_html = entry.glossary_html or ""
        dict_name = entry.dictionary or ""
        sections_by_pos: dict[str, POSSection] = {}
        order: list[str] = []

        def _add(pos_raw: str) -> None:
            pos = normalize_english_pos(pos_raw)
            if pos and pos not in sections_by_pos:
                sections_by_pos[pos] = POSSection(pos=pos, definitions=[], dictionary=dict_name)
                order.append(pos)

        if g_html:
            for m in self._GENERIC_POS_TAG_RE.finditer(g_html):
                cls_attr = m.group(1).lower()
                if "newfamily" in cls_attr or "wordfam" in cls_attr:
                    continue
                _add(m.group(2))

        for tag in entry.definition_tags:
            _add(tag)

        for line in entry.glossary_text:
            s = (line or "").strip()
            if not s or len(s) > 95:
                continue
            sl = s.lower()
            if sl.startswith(("word family", "related topics:")):
                continue
            if sl in _EN_POS_CANONICAL_MAP:
                _add(sl)
            elif any(
                re.search(rf"\b{kw}\b", sl)
                for kw in ("phrasal verb", "noun", "verb", "adjective", "adverb", "preposition", "conjunction")
            ) and ("/" in s or "[" in s or "●" in s):
                for kw in ("phrasal verb", "adjective", "adverb", "preposition", "conjunction", "noun", "verb"):
                    if re.search(rf"\b{kw}\b", sl):
                        _add(kw)
                        break

        audio_refs: list[AudioRef] = []
        seen_uri: set[str] = set()
        for uri in _SOUND_URI_RE.findall(g_html):
            if uri in seen_uri:
                continue
            seen_uri.add(uri)
            low = uri.lower()
            if "exaprons" in low or "#_" in low:
                continue
            audio_refs.append(AudioRef(uri=uri, accent=_infer_accent(uri), dictionary=dict_name))
        audio_refs.sort(key=lambda r: (0 if r.accent == "us" else (1 if r.accent == "gb" else 2)))

        clean_lines = filter_clean_plain_lines(entry.glossary_text, entry.expression)
        return ParsedEntry(
            phonetic=_extract_ipa_from_entry(entry),
            sections=[sections_by_pos[p] for p in order],
            audio_refs=audio_refs[:6],
            clean_lines=clean_lines,
            parser_name=self.name,
        )


class DictionaryParserRegistry:
    """Ordered registry of dictionary entry parsers (extensible at runtime)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._parsers: list[DictionaryEntryParser] = []
        self._parse_cache: OrderedDict[tuple[Any, ...], ParsedEntry] = OrderedDict()

    def register(self, parser: DictionaryEntryParser) -> None:
        with self._lock:
            self._parsers = [p for p in self._parsers if p.name != parser.name]
            self._parsers.append(parser)
            self._parsers.sort(key=lambda p: p.priority)
            self._parse_cache.clear()

    def unregister(self, name: str) -> None:
        with self._lock:
            self._parsers = [p for p in self._parsers if p.name != name]
            self._parse_cache.clear()

    def list_parsers(self) -> list[DictionaryEntryParser]:
        with self._lock:
            return list(self._parsers)

    def parse_entry(self, entry: TermEntry) -> ParsedEntry:
        cache_key = (
            entry.dictionary,
            entry.expression,
            entry.reading,
            hash(entry.glossary_html or ""),
            tuple((entry.glossary_text or ())[:4]),
            tuple((entry.definition_tags or ())[:4]),
        )
        with self._lock:
            cached = self._parse_cache.get(cache_key)
            if cached is not None:
                self._parse_cache.move_to_end(cache_key)
                return cached
            parsers = list(self._parsers)
        parsed: ParsedEntry | None = None
        for parser in parsers:
            try:
                if parser.matches(entry):
                    parsed = parser.parse(entry)
                    break
            except Exception:
                continue
        if parsed is None:
            parsed = GenericHtmlEntryParser().parse(entry)
        with self._lock:
            self._parse_cache[cache_key] = parsed
            if len(self._parse_cache) > 512:
                self._parse_cache.popitem(last=False)
        return parsed

    def parse_entries(
        self,
        entries: list[TermEntry],
        *,
        limit: int = 6,
    ) -> tuple[list[POSSection], list[AudioRef], str]:
        """Parse and merge POS sections, audio refs, and best phonetic across entries."""
        sections_by_pos: dict[str, POSSection] = {}
        order: list[str] = []
        audio_refs: list[AudioRef] = []
        seen_audio: set[str] = set()
        phonetic = ""

        for entry in entries[:limit]:
            parsed = self.parse_entry(entry)
            if not phonetic and parsed.phonetic:
                phonetic = parsed.phonetic
            for sec in parsed.sections:
                if not sec.pos:
                    continue
                if sec.pos not in sections_by_pos:
                    sections_by_pos[sec.pos] = POSSection(
                        pos=sec.pos,
                        definitions=[],
                        dictionary=sec.dictionary or entry.dictionary,
                    )
                    order.append(sec.pos)
                target = sections_by_pos[sec.pos]
                for d in sec.definitions:
                    if d and d not in target.definitions and len(target.definitions) < 30:
                        target.definitions.append(d)
            for ref in parsed.audio_refs:
                key = f"{ref.dictionary}::{ref.uri}"
                if key not in seen_audio:
                    seen_audio.add(key)
                    audio_refs.append(ref)

        return [sections_by_pos[p] for p in order], audio_refs, phonetic


_DEFAULT_REGISTRY = DictionaryParserRegistry()
_DEFAULT_REGISTRY.register(OaldpeEntryParser())
_DEFAULT_REGISTRY.register(LdoceEntryParser())
_DEFAULT_REGISTRY.register(YomitanEntryParser())
_DEFAULT_REGISTRY.register(GenericHtmlEntryParser())


def default_parser_registry() -> DictionaryParserRegistry:
    return _DEFAULT_REGISTRY


def register_dictionary_parser(parser: DictionaryEntryParser) -> None:
    """Register a custom ``DictionaryEntryParser`` into the global Hiroba parser registry."""
    _DEFAULT_REGISTRY.register(parser)


def parse_term_entry(entry: TermEntry) -> ParsedEntry:
    return _DEFAULT_REGISTRY.parse_entry(entry)


def parse_term_entries(entries: list[TermEntry], *, limit: int = 6) -> tuple[list[POSSection], list[AudioRef], str]:
    return _DEFAULT_REGISTRY.parse_entries(entries, limit=limit)


def extract_audio_refs_from_entries(
    entries: list[TermEntry],
    *,
    limit: int = 4,
    preferred_accent: str = "",
) -> list[AudioRef]:
    _sections, audio_refs, _phonetic = _DEFAULT_REGISTRY.parse_entries(entries, limit=limit)
    pref = (preferred_accent or "").strip().lower()
    if pref == "uk":
        pref = "gb"
    if pref in ("us", "gb") and len(audio_refs) > 1:
        def _rank(ref: AudioRef) -> int:
            acc = (ref.accent or "").strip().lower()
            if acc == pref:
                return 0
            if not acc:
                return 1
            return 2

        audio_refs = sorted(audio_refs, key=_rank)
    return audio_refs
