"""Japanese kana classification, conversion, mora counting, furigana alignment, and Lapis HTML formatters."""

from __future__ import annotations

import html
import re
from functools import lru_cache

from lapis_miner.models import FrequencyEntry, PitchAccentEntry, TermEntry

# ---------------------------------------------------------------------------
# Character classification
# ---------------------------------------------------------------------------

_KANJI_RANGES: tuple[tuple[int, int], ...] = (
    (0x4E00, 0x9FFF),    # CJK Unified Ideographs (Main)
    (0x3400, 0x4DBF),    # CJK Unified Ideographs Extension A
    (0xF900, 0xFAFF),    # CJK Compatibility Ideographs
    (0x20000, 0x2A6DF),  # CJK Unified Ideographs Extension B
    (0x2A700, 0x2B73F),  # CJK Unified Ideographs Extension C
    (0x2B740, 0x2B81F),  # CJK Unified Ideographs Extension D
    (0x2B820, 0x2CEAF),  # CJK Unified Ideographs Extension E
    (0x2CEB0, 0x2EBEF),  # CJK Unified Ideographs Extension F
    (0x2F800, 0x2FA1F),  # CJK Compatibility Ideographs Supplement
    (0x30000, 0x3134F),  # CJK Unified Ideographs Extension G
)


def is_hiragana_char(ch: str) -> bool:
    """Return True if *ch* is a single character in the Unicode Hiragana block (U+3040..U+309F)."""
    return len(ch) == 1 and 0x3040 <= ord(ch) <= 0x309F


def is_katakana_char(ch: str) -> bool:
    """Return True if *ch* is a single character in the Unicode Katakana block (U+30A0..U+30FF)."""
    return len(ch) == 1 and 0x30A0 <= ord(ch) <= 0x30FF


def is_kana_char(ch: str) -> bool:
    """Return True if *ch* is a Hiragana or Katakana character."""
    return is_hiragana_char(ch) or is_katakana_char(ch)


def is_kanji_char(ch: str) -> bool:
    """Return True if *ch* is ``々`` (U+3005) or a CJK Unified/Compatibility Ideograph."""
    if len(ch) != 1:
        return False
    cp = ord(ch)
    if cp == 0x3005:
        return True
    return any(lo <= cp <= hi for lo, hi in _KANJI_RANGES)


def is_kana(text: str) -> bool:
    """Return True if *text* is non-empty and consists exclusively of kana characters."""
    return bool(text) and all(is_kana_char(ch) for ch in text)


def has_kanji(text: str) -> bool:
    """Return True if *text* contains at least one kanji character."""
    return any(is_kanji_char(ch) for ch in text)


# ---------------------------------------------------------------------------
# Kana conversion
# ---------------------------------------------------------------------------

# Gojūon vowel columns mapped to their hiragana prolonged-sound expansion.
# Standard Japanese lengthening maps a->あ, i->い, u->う, e->え, o->う.
_GOJUON_VOWEL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("あ", "ぁあかがさざただなはばぱまゃやらゎわ"),
    ("い", "ぃいきぎしじちぢにひびぴみりゐ"),
    ("う", "ぅうくぐすずつづぬふぶぷむゅゆるゔ"),
    ("え", "ぇえけげせぜてでねへべぺめれゑ"),
    ("う", "ぉおこごそぞとどのほぼぽもょよろを"),
)

_PROLONGED_VOWEL_LOOKUP: dict[str, str] = {
    kana: vowel
    for vowel, chars in _GOJUON_VOWEL_COLUMNS
    for kana in chars
}


def katakana_to_hiragana(text: str, keep_prolonged: bool = True) -> str:
    """Convert Katakana (ァ..ヴ) to Hiragana, preserving ヵ/ヶ.

    When ``keep_prolonged`` is False, prolonged sound marks (``ー``) following a
    kana with a defined vowel column are expanded to the corresponding hiragana
    vowel (``a->あ``, ``i->い``, ``u->う``, ``e->え``, ``o->う``).
    """
    if not text:
        return ""
    out: list[str] = []
    for ch in text:
        cp = ord(ch)
        if 0x30A1 <= cp <= 0x30F4:
            out.append(chr(cp - 0x60))
        elif ch == "ー" and not keep_prolonged and out:
            expanded = _PROLONGED_VOWEL_LOOKUP.get(out[-1])
            out.append(expanded if expanded is not None else ch)
        else:
            out.append(ch)
    return "".join(out)


def hiragana_to_katakana(text: str) -> str:
    """Convert Hiragana (ぁ..ゖ, U+3041..U+3096) to Katakana."""
    if not text:
        return ""
    return "".join(
        chr(ord(ch) + 0x60) if 0x3041 <= ord(ch) <= 0x3096 else ch
        for ch in text
    )


# ---------------------------------------------------------------------------
# Mora utilities
# ---------------------------------------------------------------------------

_COMBINING_MORA_KANA = frozenset("ぁぃぅぇぉゃゅょゎァィゥェォャュョヮ")


def get_kana_morae(reading: str) -> list[str]:
    """Split *reading* into Japanese morae.

    Small yōon/vowel kana merge into the preceding mora when one exists, while
    ``っ``/``ッ``, ``ん``/``ン``, and ``ー`` each occupy their own mora.
    """
    if not reading:
        return []
    morae: list[str] = []
    for ch in reading:
        if ch in _COMBINING_MORA_KANA and morae:
            morae[-1] += ch
        else:
            morae.append(ch)
    return morae


def get_kana_mora_count(reading: str) -> int:
    """Return the number of morae in *reading*."""
    return len(get_kana_morae(reading))


def split_kana_moras(reading: str) -> list[str]:
    """Filter *reading* to kana characters and split into morae."""
    if not reading:
        return []
    kana_only = "".join(ch for ch in reading if is_kana_char(ch))
    return get_kana_morae(kana_only)


# ---------------------------------------------------------------------------
# Furigana alignment (bottom-up dynamic programming)
# ---------------------------------------------------------------------------

_ANKI_FURIGANA_RE = re.compile(r" ?[^\s\[\]]+\[([^\[\]]+)\]")


def _partition_expression_runs(expression: str) -> list[tuple[bool, str]]:
    """Split *expression* into alternating ``(is_kana_run, text)`` runs."""
    runs: list[tuple[bool, str]] = []
    cur_is_kana = is_kana_char(expression[0])
    start = 0
    for idx in range(1, len(expression)):
        ch_is_kana = is_kana_char(expression[idx])
        if ch_is_kana != cur_is_kana:
            runs.append((cur_is_kana, expression[start:idx]))
            cur_is_kana = ch_is_kana
            start = idx
    runs.append((cur_is_kana, expression[start:]))
    return runs


@lru_cache(maxsize=2048)
def _align_furigana_cached(expression: str, reading: str) -> tuple[tuple[str, str], ...]:
    """Align *expression* against *reading* via O(K * N) bottom-up DP.

    Counts valid alignments capped at 2 (0 = none, 1 = unique, 2 = ambiguous).
    Each kana run acts as an exact anchor (after hiragana + prolonged-sound
    normalization) and each non-kana run must consume at least ``len(run)``
    characters of *reading*. Returns the unique segmentation if and only if
    exactly one valid alignment exists; otherwise falls back to pairing the full
    expression with the full reading.
    """
    if not expression:
        return ()
    if not reading or reading == expression:
        return ((expression, ""),)

    norm_read = katakana_to_hiragana(reading, keep_prolonged=False)
    if is_kana(expression) and katakana_to_hiragana(expression, keep_prolonged=False) == norm_read:
        return ((expression, ""),)

    runs = _partition_expression_runs(expression)
    num_runs = len(runs)
    read_len = len(norm_read)

    # ways[i][j] = min(2, number of alignments of runs[:i] to norm_read[:j])
    # prev_pos[i][j] = starting reading index for runs[i - 1] when unique
    ways: list[list[int]] = [[0] * (read_len + 1) for _ in range(num_runs + 1)]
    prev_pos: list[list[int]] = [[-1] * (read_len + 1) for _ in range(num_runs + 1)]
    ways[0][0] = 1

    for i, (run_is_kana, run_text) in enumerate(runs):
        cur_row = ways[i]
        nxt_row = ways[i + 1]
        nxt_prev = prev_pos[i + 1]

        if run_is_kana:
            anchor = katakana_to_hiragana(run_text, keep_prolonged=False)
            anc_len = len(anchor)
            limit = read_len - anc_len + 1
            for p in range(max(0, limit)):
                w = cur_row[p]
                if w and norm_read[p : p + anc_len] == anchor:
                    j = p + anc_len
                    total = nxt_row[j] + w
                    nxt_row[j] = 2 if total > 2 else total
                    nxt_prev[j] = p
        else:
            min_span = len(run_text)
            running_ways = 0
            last_valid_p = -1
            for j in range(min_span, read_len + 1):
                p = j - min_span
                w = cur_row[p]
                if w:
                    running_ways = 2 if running_ways + w > 2 else running_ways + w
                    last_valid_p = p
                if running_ways:
                    nxt_row[j] = running_ways
                    nxt_prev[j] = last_valid_p

    if ways[num_runs][read_len] != 1:
        return ((expression, reading),)

    # Reconstruct the unique alignment backwards.
    aligned: list[tuple[str, str]] = [("", "")] * num_runs
    end = read_len
    for i in range(num_runs, 0, -1):
        start = prev_pos[i][end]
        run_is_kana, run_text = runs[i - 1]
        aligned[i - 1] = (run_text, "" if run_is_kana else reading[start:end])
        end = start
    return tuple(aligned)


def distribute_furigana(expression: str, reading: str) -> list[tuple[str, str]]:
    """Distribute *reading* across *expression* into ``(surface, ruby)`` segments."""
    return list(_align_furigana_cached(expression, reading))


def format_furigana_segments(segments: list[tuple[str, str]]) -> str:
    """Format ``(surface, ruby)`` segments into Anki bracket furigana syntax."""
    out: list[str] = []
    for surface, ruby in segments:
        if not surface:
            continue
        if ruby:
            if out and not out[-1].endswith(" "):
                out.append(" ")
            out.append(f"{surface}[{ruby}]")
        else:
            out.append(surface)
    return "".join(out)


def build_furigana(expression: str, reading: str) -> str:
    """Build Anki bracket furigana notation from *expression* and *reading*."""
    expr = (expression or "").strip()
    read = (reading or "").strip()
    if not expr or not read or expr == read:
        return expr
    return format_furigana_segments(distribute_furigana(expr, read))


def furigana_to_reading(furigana: str) -> str:
    """Extract the plain reading string from Anki bracket furigana notation."""
    if not furigana:
        return ""
    return _ANKI_FURIGANA_RE.sub(r"\1", furigana)


# ---------------------------------------------------------------------------
# Pitch accent & Anki Lapis formatters
# ---------------------------------------------------------------------------

_INT_RE = re.compile(r"\d+")
_PITCH_HINT_VA_KEYWORDS = ("kifuku", "起伏", "動詞", "形容詞", "verb", "adj-i")
_VA_EXACT_TAGS = frozenset(
    {"v1", "v5", "vk", "vs", "vz", "adj-i", "v", "vt", "vi", "動詞", "形容詞", "一段", "五段"}
)
_VA_TAG_PREFIXES = ("v5", "v1", "vs", "adj-i")


def get_downstep_position(position: int | str) -> int:
    """Convert a pitch accent position (int or H/L pattern string) to an integer downstep index."""
    if isinstance(position, int) and not isinstance(position, bool):
        return position
    if isinstance(position, str):
        pattern = position.strip().upper()
        if not pattern or any(ch not in ("H", "L") for ch in pattern):
            return -1
        drop_idx = pattern.find("HL")
        if drop_idx != -1:
            return drop_idx + 1
        if pattern.startswith("L"):
            return 0
    return -1


def get_pitch_category(reading: str, position: int, is_verb_or_adj: bool = False) -> str:
    """Classify a pitch accent downstep position into a Lapis pitch category name."""
    if position < 0:
        return ""
    if position == 0:
        return "heiban"
    if is_verb_or_adj:
        return "kifuku"
    if position == 1:
        return "atamadaka"
    mora_count = len(split_kana_moras(reading))
    if mora_count > 0 and position >= mora_count:
        return "odaka"
    return "nakadaka"


def _normalize_pitch_hint_digits(text: str) -> str:
    """Replace circled numerals (⓪..⑳) and fullwidth digits (０..９) with ASCII digits."""
    out: list[str] = []
    for ch in text:
        cp = ord(ch)
        if cp == 0x24EA:  # ⓪
            out.append(" 0 ")
        elif 0x2460 <= cp <= 0x2473:  # ①..⑳
            out.append(f" {cp - 0x2460 + 1} ")
        elif 0xFF10 <= cp <= 0xFF19:  # ０..９
            out.append(chr(ord("0") + cp - 0xFF10))
        else:
            out.append(ch)
    return "".join(out)


def parse_pitch_hint(
    text: str,
    reading: str = "",
    source: str = "manual",
    is_verb_or_adj: bool = False,
) -> list[PitchAccentEntry]:
    """Parse a free-form pitch accent hint string into ``PitchAccentEntry`` objects."""
    if not text or not text.strip():
        return []
    normalized = _normalize_pitch_hint_digits(text)
    lowered = text.lower()
    marked_va = is_verb_or_adj or any(kw in lowered for kw in _PITCH_HINT_VA_KEYWORDS)
    tags = ["v"] if marked_va else []

    entries: list[PitchAccentEntry] = []
    seen: set[int] = set()
    for match in _INT_RE.finditer(normalized):
        pos = int(match.group(0))
        if 0 <= pos <= 30 and pos not in seen:
            seen.add(pos)
            entries.append(
                PitchAccentEntry(
                    dictionary=source,
                    reading=reading,
                    position=pos,
                    tags=list(tags),
                )
            )
    return entries


def _tags_indicate_verb_or_adj(tags: list[str]) -> bool:
    """Return True if any pitch/POS tag indicates a verb or i-adjective."""
    for raw_tag in tags:
        tag = raw_tag.strip().lower()
        if not tag:
            continue
        if tag in _VA_EXACT_TAGS or tag.startswith(_VA_TAG_PREFIXES):
            return True
    return False


def format_pitch_fields(
    pitches: list[PitchAccentEntry],
    reading: str,
    is_verb_or_adj: bool = False,
) -> tuple[str, str]:
    """Format pitch entries into Lapis ``(PitchPosition HTML, PitchCategories)`` fields."""
    if not pitches:
        return ("", "")

    ordered_positions: list[int] = []
    pos_is_va: dict[int, bool] = {}
    pos_reading: dict[int, str] = {}

    for entry in pitches:
        pos = entry.position
        if pos < 0:
            continue
        entry_va = is_verb_or_adj or _tags_indicate_verb_or_adj(entry.tags)
        if pos not in pos_is_va:
            ordered_positions.append(pos)
            pos_is_va[pos] = entry_va
            pos_reading[pos] = reading or entry.reading
        elif entry_va:
            pos_is_va[pos] = True

    if not ordered_positions:
        return ("", "")

    if len(ordered_positions) == 1:
        pos_html = f"<span>[{ordered_positions[0]}]</span>"
    else:
        items = "".join(f"<li><span>[{pos}]</span></li>" for pos in ordered_positions)
        pos_html = f"<ol>{items}</ol>"

    categories: list[str] = []
    seen_cats: set[str] = set()
    for pos in ordered_positions:
        cat = get_pitch_category(pos_reading[pos], pos, is_verb_or_adj=pos_is_va[pos])
        if cat and cat not in seen_cats:
            seen_cats.add(cat)
            categories.append(cat)

    return (pos_html, ",".join(categories))


def format_frequency_fields(freqs: list[FrequencyEntry]) -> tuple[str, str]:
    """Format frequency entries into Lapis ``(Frequency HTML, FreqSort harmonic mean)``."""
    if not freqs:
        return ("", "")

    seen: set[tuple[str, str]] = set()
    items: list[str] = []
    positive_vals: list[int] = []

    for entry in freqs:
        dict_name = (entry.dictionary or "").strip()
        display = (entry.display_value or "").strip()
        if not display and entry.value is not None:
            display = str(entry.value)
        if not display:
            continue

        dedup_key = (dict_name, display)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        if dict_name:
            items.append(f"<li>{html.escape(dict_name)}: {html.escape(display)}</li>")
        else:
            items.append(f"<li>{html.escape(display)}</li>")

        val = entry.value
        if val is None:
            m = _INT_RE.search(display)
            if m:
                val = int(m.group(0))
        if val is not None and val > 0:
            positive_vals.append(val)

    freq_html = f'<ul style="text-align: left;">{"".join(items)}</ul>' if items else ""
    if positive_vals:
        harmonic = len(positive_vals) / sum(1.0 / v for v in positive_vals)
        freq_sort = str(round(harmonic))
    else:
        freq_sort = ""
    return (freq_html, freq_sort)


def format_glossary_html(entries: list[TermEntry]) -> str:
    """Format term entries into a Lapis-compatible Yomitan glossary HTML block."""
    if not entries:
        return ""

    items: list[str] = []
    for entry in entries:
        if entry.glossary_html:
            body = entry.glossary_html
        elif entry.glossary_text:
            body = "<br>".join(
                html.escape(line) for line in entry.glossary_text if line
            )
        else:
            continue

        if not body:
            continue

        meta_parts = [t.strip() for t in entry.definition_tags if t and t.strip()]
        if entry.dictionary:
            meta_parts.append(entry.dictionary)
        header = f"<i>({html.escape(', '.join(meta_parts))})</i> " if meta_parts else ""
        dict_attr = html.escape(entry.dictionary or "", quote=True)
        items.append(f'<li data-dictionary="{dict_attr}">{header}{body}</li>')

    if not items:
        return ""
    return f'<div style="text-align: left;" class="yomitan-glossary"><ol>{"".join(items)}</ol></div>'
