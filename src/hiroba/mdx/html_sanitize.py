"""Allowlist HTML sanitizer and Japanese reading extractor for untrusted MDX definitions."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

from hiroba.yomitan.furigana import is_kana, katakana_to_hiragana

_MDX_DROP_CONTENT_TAGS = frozenset({
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "head",
    "svg",
    "math",
    "template",
    "form",
    "noscript",
    "applet",
    "audio",
    "video",
    "canvas",
})
_MDX_VOID_TAGS = frozenset({"br", "hr", "img", "wbr"})
_MDX_ALLOWED_TAGS = frozenset({
    "a",
    "abbr",
    "b",
    "bdi",
    "bdo",
    "blockquote",
    "br",
    "caption",
    "chn",
    "cite",
    "code",
    "col",
    "colgroup",
    "dd",
    "deft",
    "del",
    "details",
    "dfn",
    "div",
    "dl",
    "dt",
    "em",
    "figcaption",
    "figure",
    "font",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "i",
    "img",
    "ins",
    "kbd",
    "li",
    "mark",
    "ol",
    "p",
    "pre",
    "q",
    "rp",
    "rt",
    "ruby",
    "s",
    "samp",
    "small",
    "span",
    "strong",
    "sub",
    "summary",
    "sup",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "tt",
    "u",
    "ul",
    "var",
    "wbr",
})
_MDX_BLOCK_BREAK_TAGS = frozenset({
    "br",
    "p",
    "div",
    "li",
    "tr",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "dt",
    "dd",
    "blockquote",
    "hr",
})
_MDX_GLOBAL_ALLOWED_ATTRS = frozenset({
    "class",
    "id",
    "lang",
    "dir",
    "title",
    "colspan",
    "rowspan",
    "align",
    "color",
    "size",
})
_MDX_UNSAFE_CSS_RE = re.compile(
    r"(?:url\s*\(|expression\s*\(|javascript:|vbscript:|@import|behavior\s*:|-moz-binding)",
    re.IGNORECASE,
)
_MDX_SAFE_DATA_IMG_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$",
    re.IGNORECASE,
)
_MDX_CTRL_WS_RE = re.compile(r"[\x00-\x20\x7f]+")


def _sanitize_mdx_url(value: str, *, allow_sound_entry: bool = True) -> str:
    raw = html.unescape(value or "").strip()
    if not raw:
        return ""
    compact = _MDX_CTRL_WS_RE.sub("", raw).lower()
    if compact.startswith(("javascript:", "vbscript:", "file:")):
        return ""
    if compact.startswith("data:"):
        return raw if _MDX_SAFE_DATA_IMG_RE.match(raw) else ""
    if ":" in compact.split("/", 1)[0]:
        scheme = compact.split(":", 1)[0]
        allowed = {"http", "https", "mailto"}
        if allow_sound_entry:
            allowed |= {"entry", "sound", "bword"}
        if scheme not in allowed:
            return ""
    return raw


def _sanitize_mdx_style(value: str) -> str:
    raw = (value or "").strip()
    if not raw or _MDX_UNSAFE_CSS_RE.search(raw):
        return ""
    return raw


class _MDXHTMLSanitizer(HTMLParser):
    """Allowlist HTML sanitizer & plain-text extractor for untrusted MDX definitions."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._html_parts: list[str] = []
        self._plain_parts: list[str] = []
        self._drop_stack: list[str] = []
        self._rt_depth: int = 0
        self._open_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self._drop_stack:
            if t in _MDX_DROP_CONTENT_TAGS:
                self._drop_stack.append(t)
            return
        if t in _MDX_DROP_CONTENT_TAGS:
            self._drop_stack.append(t)
            return
        if t == "rt":
            self._rt_depth += 1
        if t in _MDX_BLOCK_BREAK_TAGS:
            self._plain_parts.append("\n")
        if t not in _MDX_ALLOWED_TAGS:
            return

        safe_attrs: list[str] = []
        for attr_name, attr_val in attrs:
            if not attr_name:
                continue
            k = attr_name.lower()
            if k.startswith("on"):
                continue
            v = "" if attr_val is None else attr_val
            if k in _MDX_GLOBAL_ALLOWED_ATTRS or (k.startswith("data-") and len(k) > 5):
                safe_attrs.append(f'{k}="{html.escape(v, quote=True)}"')
            elif k == "style":
                clean_style = _sanitize_mdx_style(v)
                if clean_style:
                    safe_attrs.append(f'style="{html.escape(clean_style, quote=True)}"')
            elif k == "href" and t == "a":
                clean_url = _sanitize_mdx_url(v, allow_sound_entry=True)
                if clean_url:
                    safe_attrs.append(f'href="{html.escape(clean_url, quote=True)}"')
            elif k == "src" and t == "img":
                clean_url = _sanitize_mdx_url(v, allow_sound_entry=False)
                if clean_url:
                    safe_attrs.append(f'src="{html.escape(clean_url, quote=True)}"')
            elif k == "alt" and t == "img":
                safe_attrs.append(f'alt="{html.escape(v, quote=True)}"')

        attr_str = (" " + " ".join(safe_attrs)) if safe_attrs else ""
        if t in _MDX_VOID_TAGS:
            self._html_parts.append(f"<{t}{attr_str}>")
        else:
            self._html_parts.append(f"<{t}{attr_str}>")
            self._open_tags.append(t)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _MDX_DROP_CONTENT_TAGS:
            return
        self.handle_starttag(tag, attrs)
        if t not in _MDX_VOID_TAGS and self._open_tags and self._open_tags[-1] == t:
            self._open_tags.pop()
            self._html_parts.append(f"</{t}>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._drop_stack:
            if t in self._drop_stack:
                while self._drop_stack:
                    popped = self._drop_stack.pop()
                    if popped == t:
                        break
            return
        if t == "rt" and self._rt_depth > 0:
            self._rt_depth -= 1
        if t in _MDX_BLOCK_BREAK_TAGS:
            self._plain_parts.append("\n")
        if t in _MDX_ALLOWED_TAGS and t not in _MDX_VOID_TAGS and t in self._open_tags:
            while self._open_tags:
                popped = self._open_tags.pop()
                self._html_parts.append(f"</{popped}>")
                if popped == t:
                    break

    def handle_data(self, data: str) -> None:
        if self._drop_stack or not data:
            return
        self._html_parts.append(html.escape(data, quote=False))
        if self._rt_depth == 0:
            self._plain_parts.append(data)

    def finalize(self) -> tuple[list[str], str]:
        while self._open_tags:
            self._html_parts.append(f"</{self._open_tags.pop()}>")
        cleaned_html = "".join(self._html_parts).strip()
        plain_src = "".join(self._plain_parts)
        lines: list[str] = []
        for raw_line in plain_src.splitlines():
            line = re.sub(r"\s+", " ", raw_line).strip()
            if line:
                lines.append(line)
        safe_html = f'<div class="mdx-entry">{cleaned_html}</div>' if cleaned_html else ""
        return lines, safe_html


# Common Japanese dictionary reading patterns in MDX HTML/text
_READING_HEAD_RE = re.compile(r"^([\u3040-\u309f\u30a0-\u30ffー・‐\-\s]{1,30})\s*[【〔《（「]")
_READING_BRACKET_RE = re.compile(r"[【〔《（(]\s*([\u3040-\u309f\u30a0-\u30ffー]{1,24})\s*[】〕》）)]")
_READING_CLASS_RE = re.compile(
    r'<[^>]+class=["\'][^"\']*(?:reading|kana|yomi|pron|hiragana)[^"\']*["\'][^>]*>\s*([\u3040-\u309f\u30a0-\u30ffー]{1,24})\s*</',
    re.IGNORECASE,
)


def extract_mdx_reading(headword: str, raw_html: str, plain_text: str) -> str:
    """Heuristically extract Japanese kana reading from an MDX definition."""
    if is_kana(headword):
        return katakana_to_hiragana(headword)

    m = _READING_CLASS_RE.search(raw_html)
    if m:
        cand = re.sub(r"[・‐\-\s]", "", m.group(1))
        if cand and is_kana(cand):
            return katakana_to_hiragana(cand)

    first_line = plain_text.splitlines()[0].strip() if plain_text else ""
    m = _READING_HEAD_RE.match(first_line)
    if m:
        cand = re.sub(r"[・‐\-\s]", "", m.group(1))
        if cand and is_kana(cand):
            return katakana_to_hiragana(cand)

    m = _READING_BRACKET_RE.search(first_line[:60])
    if m:
        cand = m.group(1).strip()
        if cand and is_kana(cand):
            return katakana_to_hiragana(cand)

    return ""


def sanitize_mdx_html(raw_html: str) -> tuple[list[str], str]:
    """Convert raw MDX entry HTML into (plain_lines, safe_html) using an allowlist parser."""
    if not raw_html:
        return [], ""
    parser = _MDXHTMLSanitizer()
    parser.feed(raw_html)
    parser.close()
    return parser.finalize()
