"""Pure-Python direct reader for MDict (.mdx) v1.2 / v2.0 dictionaries."""

from __future__ import annotations

import bisect
import ctypes
import html
from html.parser import HTMLParser
import logging
import re
import struct
import threading
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hiroba.yomitan.furigana import is_kana, katakana_to_hiragana

logger = logging.getLogger(__name__)


class MDXError(Exception):
    """Raised when an .mdx file cannot be parsed or read."""


# ---------------------------------------------------------------------------
# Pure-Python RIPEMD-128 (needed for MDict v2.0 encrypted key-block info)
# ---------------------------------------------------------------------------

_R1 = (
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
    7, 4, 13, 1, 10, 6, 15, 3, 12, 0, 9, 5, 2, 14, 11, 8,
    3, 10, 14, 4, 9, 15, 8, 1, 2, 7, 0, 6, 13, 11, 5, 12,
    1, 9, 11, 10, 0, 8, 12, 4, 13, 3, 7, 15, 14, 5, 6, 2,
)
_R2 = (
    5, 14, 7, 0, 9, 2, 11, 4, 13, 6, 15, 8, 1, 10, 3, 12,
    6, 11, 3, 7, 0, 13, 5, 10, 14, 15, 8, 12, 4, 9, 1, 2,
    15, 5, 1, 3, 7, 14, 6, 9, 11, 8, 12, 2, 10, 0, 4, 13,
    8, 6, 4, 1, 3, 11, 15, 0, 5, 12, 2, 13, 9, 7, 10, 14,
)
_S1 = (
    11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8,
    7, 6, 8, 13, 11, 9, 7, 15, 7, 12, 15, 9, 11, 7, 13, 12,
    11, 13, 6, 7, 14, 9, 13, 15, 14, 8, 13, 6, 5, 12, 7, 5,
    11, 12, 14, 15, 14, 15, 9, 8, 9, 14, 5, 6, 8, 6, 5, 12,
)
_S2 = (
    8, 9, 9, 11, 13, 15, 15, 5, 7, 7, 8, 11, 14, 14, 12, 6,
    9, 13, 15, 7, 12, 8, 9, 11, 7, 7, 12, 7, 6, 15, 13, 11,
    9, 7, 15, 11, 8, 6, 6, 14, 12, 13, 5, 14, 13, 13, 7, 5,
    15, 5, 8, 11, 14, 14, 6, 14, 6, 9, 12, 9, 12, 5, 15, 8,
)


def _rol32(x: int, n: int) -> int:
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def _ripemd128(data: bytes) -> bytes:
    """Compute 16-byte RIPEMD-128 digest (pure Python, standard spec)."""
    ml = len(data) * 8
    padded = bytearray(data)
    padded.append(0x80)
    while (len(padded) % 64) != 56:
        padded.append(0)
    padded.extend(struct.pack("<Q", ml))

    h0 = 0x67452301
    h1 = 0xEFCDAB89
    h2 = 0x98BADCFE
    h3 = 0x10325476

    for off in range(0, len(padded), 64):
        x = struct.unpack_from("<16I", padded, off)
        a1, b1, c1, d1 = h0, h1, h2, h3
        a2, b2, c2, d2 = h0, h1, h2, h3

        for j in range(64):
            if j < 16:
                f1 = b1 ^ c1 ^ d1
                k1 = 0x00000000
                f2 = (b2 & d2) | (c2 & (~d2 & 0xFFFFFFFF))
                k2 = 0x50A28BE6
            elif j < 32:
                f1 = (b1 & c1) | ((~b1 & 0xFFFFFFFF) & d1)
                k1 = 0x5A827999
                f2 = (b2 | (~c2 & 0xFFFFFFFF)) ^ d2
                k2 = 0x5C4DD124
            elif j < 48:
                f1 = (b1 | (~c1 & 0xFFFFFFFF)) ^ d1
                k1 = 0x6ED9EBA1
                f2 = (b2 & c2) | ((~b2 & 0xFFFFFFFF) & d2)
                k2 = 0x6D703EF3
            else:
                f1 = (b1 & d1) | (c1 & (~d1 & 0xFFFFFFFF))
                k1 = 0x8F1BBCDC
                f2 = b2 ^ c2 ^ d2
                k2 = 0x00000000

            t1 = _rol32((a1 + f1 + x[_R1[j]] + k1) & 0xFFFFFFFF, _S1[j])
            a1, d1, c1, b1 = d1, c1, b1, t1

            t2 = _rol32((a2 + f2 + x[_R2[j]] + k2) & 0xFFFFFFFF, _S2[j])
            a2, d2, c2, b2 = d2, c2, b2, t2

        t = (h1 + c1 + d2) & 0xFFFFFFFF
        h1 = (h2 + d1 + a2) & 0xFFFFFFFF
        h2 = (h3 + a1 + b2) & 0xFFFFFFFF
        h3 = (h0 + b1 + c2) & 0xFFFFFFFF
        h0 = t

    return struct.pack("<4I", h0, h1, h2, h3)


def _fast_decrypt(data: bytes, key: bytes) -> bytes:
    """MDict v2.0 fast XOR/nibble decryption for encrypted key-block info."""
    b = bytearray(data)
    prev = 0x36
    klen = len(key)
    for i in range(len(b)):
        t = (b[i] >> 4 | b[i] << 4) & 0xFF
        t = t ^ prev ^ (i & 0xFF) ^ key[i % klen]
        prev = b[i]
        b[i] = t
    return bytes(b)


# ---------------------------------------------------------------------------
# LZO decompression via system liblzo2.so.2 (ctypes) or python-lzo fallback
# ---------------------------------------------------------------------------

_PYTHON_LZO: Any = None
_PYTHON_LZO_CHECKED = False
_LIBLZO2: Any = None
_LIBLZO2_CHECKED = False
_LZO_INIT_LOCK = threading.Lock()


def _decompress_lzo(comp_data: bytes, decomp_size: int) -> bytes:
    """Decompress MDict LZO1X block using python-lzo or system liblzo2.so.2."""
    global _PYTHON_LZO, _PYTHON_LZO_CHECKED, _LIBLZO2, _LIBLZO2_CHECKED

    if not _PYTHON_LZO_CHECKED:
        with _LZO_INIT_LOCK:
            if not _PYTHON_LZO_CHECKED:
                try:
                    import lzo  # type: ignore[import-not-found]

                    _PYTHON_LZO = lzo
                except ImportError:
                    _PYTHON_LZO = None
                _PYTHON_LZO_CHECKED = True

    if _PYTHON_LZO is not None:
        return _PYTHON_LZO.decompress(b"\xf0" + struct.pack(">I", decomp_size) + comp_data)

    if not _LIBLZO2_CHECKED:
        with _LZO_INIT_LOCK:
            if not _LIBLZO2_CHECKED:
                found_lib: Any = None
                for name in ("liblzo2.so.2", "liblzo2.so", "libminilzo.so.0"):
                    try:
                        lib = ctypes.CDLL(name)
                        lib.lzo1x_decompress_safe.argtypes = [
                            ctypes.c_char_p,
                            ctypes.c_size_t,
                            ctypes.c_char_p,
                            ctypes.POINTER(ctypes.c_size_t),
                            ctypes.c_void_p,
                        ]
                        lib.lzo1x_decompress_safe.restype = ctypes.c_int
                        found_lib = lib
                        break
                    except OSError:
                        continue
                _LIBLZO2 = found_lib
                _LIBLZO2_CHECKED = True

    if _LIBLZO2 is None:
        raise MDXError("此 MDX 词典使用 LZO 压缩，但未找到 liblzo2 或 python-lzo 库。")

    out_buf = ctypes.create_string_buffer(max(decomp_size + 64, 256))
    out_len = ctypes.c_size_t(len(out_buf))
    rc = _LIBLZO2.lzo1x_decompress_safe(
        comp_data,
        len(comp_data),
        out_buf,
        ctypes.byref(out_len),
        None,
    )
    if rc != 0:
        raise MDXError(f"LZO 解压失败 (error code {rc})")
    return out_buf.raw[: out_len.value]


def _decompress_block(block: bytes, decomp_size: int) -> bytes:
    """Decompress a single MDict key/record block (raw / LZO / zlib)."""
    if len(block) < 8:
        raise MDXError("MDX 数据块长度不足。")
    comp_type = block[:4]
    # bytes 4..8 are big-endian Adler32 checksum of uncompressed data
    payload = block[8:]

    if comp_type == b"\x00\x00\x00\x00":
        return payload
    if comp_type == b"\x01\x00\x00\x00":
        return _decompress_lzo(payload, decomp_size)
    if comp_type == b"\x02\x00\x00\x00":
        try:
            return zlib.decompress(payload)
        except zlib.error as exc:
            raise MDXError(f"Zlib 解压失败: {exc}") from exc
    raise MDXError(f"不支持的 MDX 压缩格式: {comp_type.hex()}")


# ---------------------------------------------------------------------------
# HTML cleanup & Japanese reading extraction from MDX definitions
# ---------------------------------------------------------------------------

_ATTR_RE = re.compile(r'(\w+)=(?:"([^"]*)"|\'([^\']*)\')')
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LINK_REDIRECT_RE = re.compile(r"^@@@LINK=(.+)$", re.IGNORECASE)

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


def _hiragana_to_katakana(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x3041 <= code <= 0x3096:
            out.append(chr(code + 0x60))
        else:
            out.append(ch)
    return "".join(out)


def find_sibling_mdd_files(mdx_path: Path | str) -> list[Path]:
    """Discover sibling ``.mdd`` resource files (``foo.mdd``, ``foo.1.mdd``, ...) next to an ``.mdx``."""
    p = Path(mdx_path)
    parent = p.parent
    if not parent.is_dir():
        return []
    stem_low = p.stem.lower()
    pattern = re.compile(rf"^{re.escape(stem_low)}(?:\.(\d+))?\.mdd$", re.IGNORECASE)
    found: list[tuple[int, Path]] = []
    try:
        for child in parent.iterdir():
            if not child.is_file():
                continue
            m = pattern.match(child.name)
            if m:
                idx = int(m.group(1)) if m.group(1) is not None else 0
                found.append((idx, child.resolve()))
    except OSError:
        return []
    found.sort(key=lambda item: (item[0], item[1].name.lower()))
    return [item[1] for item in found]


@dataclass
class MDXMetadata:
    """Header metadata parsed from an .mdx / .mdd dictionary file."""

    title: str
    description: str
    version: float
    encoding: str
    entry_count: int
    key_case_sensitive: bool = False


class _BaseMDictReader:
    """Low-memory MDict v1.2/v2.0 reader shared by MDX (text) and MDD (binary resources).

    For large sorted files (>20k entries or all MDD files), stores only the tiny
    key-block header table (~50 KB RAM) and binary-searches + decompresses individual
    key/record blocks on demand instead of loading millions of keys into Python dicts.
    """

    _ON_DEMAND_ENTRY_THRESHOLD = 20_000

    def __init__(
        self,
        path: Path | str,
        *,
        is_mdd: bool = False,
        block_cache_size: int = 12,
        key_block_cache_size: int = 8,
    ) -> None:
        self.path = Path(path).resolve()
        if not self.path.is_file():
            raise MDXError(f"找不到 MDict 文件: {self.path}")

        self._is_mdd = is_mdd
        self._lock = threading.RLock()
        self._fh: Any = None
        self._block_cache_size = max(4, block_cache_size)
        self._block_cache: OrderedDict[int, bytes] = OrderedDict()
        self._key_block_cache_size = max(4, key_block_cache_size)
        self._key_block_cache: OrderedDict[int, list[tuple[int, str]]] = OrderedDict()
        self._key_block_index_cache: OrderedDict[int, dict[str, list[int]]] = OrderedDict()

        # Header & section layout
        self._version: float = 2.0
        self._encoding: str = "utf-16-le" if is_mdd else "utf-8"
        self._number_format: str = ">Q"
        self._number_width: int = 8
        self._encrypted: int = 0
        self._key_case_sensitive: bool = False

        # On-demand key-block index (tiny footprint: ~100-1000 tuples total)
        self._on_demand_keys: bool = False
        self._key_blocks: list[tuple[int, int, int, str, str]] = []  # (file_off, comp, decomp, first_low, last_low)
        self._key_block_firsts: list[str] = []

        # Full in-memory fallback (only for tiny <=20k or unsorted files)
        self._key_index: dict[str, list[tuple[int, int]]] = {}
        self._norm_index: dict[str, list[str]] = {}

        # Record block table: parallel arrays for fast bisect
        self._rec_decomp_starts: list[int] = []
        self._rec_blocks: list[tuple[int, int, int]] = []  # (file_offset, comp_size, decomp_size)

        self.metadata = self._parse_structure()

    @property
    def entry_count(self) -> int:
        return self.metadata.entry_count

    def _ensure_fh(self) -> Any:
        if self._fh is None or self._fh.closed:
            self._fh = self.path.open("rb")
        return self._fh

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
            self._block_cache.clear()
            self._key_block_cache.clear()
            self._key_block_index_cache.clear()

    # ------------------------------------------------------------------
    # Structure & Index Parsing
    # ------------------------------------------------------------------

    def _parse_structure(self) -> MDXMetadata:
        with self.path.open("rb") as f:
            # 1) Header XML (UTF-16LE)
            header_len_bytes = f.read(4)
            if len(header_len_bytes) < 4:
                raise MDXError("无效的 MDict 文件头。")
            header_len = struct.unpack(">I", header_len_bytes)[0]
            header_bytes = f.read(header_len)
            if len(header_bytes) < header_len:
                raise MDXError("MDict 文件头截断。")
            _adler32 = f.read(4)

            header_text = header_bytes.decode("utf-16-le", errors="replace").rstrip("\x00")
            attrs = self._parse_header_attrs(header_text)

            version_str = attrs.get("GeneratedByEngineVersion", "2.0")
            try:
                self._version = float(version_str)
            except ValueError:
                self._version = 2.0

            if self._version < 2.0:
                self._number_format = ">I"
                self._number_width = 4
            else:
                self._number_format = ">Q"
                self._number_width = 8

            if self._is_mdd:
                self._encoding = "utf-16-le"
            else:
                enc_raw = attrs.get("Encoding", "UTF-8").strip().upper()
                if enc_raw in ("GBK", "GB2312", "GB18030"):
                    self._encoding = "gb18030"
                elif enc_raw in ("BIG5", "BIG-5"):
                    self._encoding = "big5"
                elif enc_raw in ("UTF-16", "UTF16", "UTF-16LE"):
                    self._encoding = "utf-16-le"
                else:
                    self._encoding = "utf-8"

            enc_flag_raw = attrs.get("Encrypted", "0").strip().lower()
            if enc_flag_raw in ("yes", "true"):
                self._encrypted = 1
            elif enc_flag_raw in ("no", "false", ""):
                self._encrypted = 0
            else:
                try:
                    self._encrypted = int(enc_flag_raw)
                except ValueError:
                    self._encrypted = 0

            self._key_case_sensitive = (
                False
                if self._is_mdd
                else attrs.get("KeyCaseSensitive", "No").strip().lower() == "yes"
            )

            title = html.unescape(attrs.get("Title", "")).strip() or self.path.stem
            description = html.unescape(attrs.get("Description", "")).strip()
            description = _HTML_TAG_RE.sub("", description).strip()[:300]

            # 2) Key Section
            key_offset = f.tell()
            num_entries, record_section_offset = self._read_key_section(f, key_offset)

            # 3) Record Section Header (metadata only; record blocks read on demand!)
            f.seek(record_section_offset)
            self._read_record_header(f)

            return MDXMetadata(
                title=title,
                description=description,
                version=self._version,
                encoding=self._encoding,
                entry_count=num_entries,
                key_case_sensitive=self._key_case_sensitive,
            )

    @staticmethod
    def _parse_header_attrs(header_xml: str) -> dict[str, str]:
        return {k: (v1 or v2) for k, v1, v2 in _ATTR_RE.findall(header_xml)}

    def _read_number(self, data: bytes, pos: int) -> tuple[int, int]:
        val = struct.unpack_from(self._number_format, data, pos)[0]
        return int(val), pos + self._number_width

    def _read_key_section(self, f: Any, key_offset: int) -> tuple[int, int]:
        f.seek(key_offset)
        num_fields = 5 if self._version >= 2.0 else 4
        hdr_bytes = f.read(num_fields * self._number_width)
        if len(hdr_bytes) < num_fields * self._number_width:
            raise MDXError("MDict 关键词区头信息不完整。")

        if self._encrypted & 1:
            raise MDXError("此 MDict 词典使用了需要注册密钥的加密方式 (Encrypted=1)，暂不支持。")

        pos = 0
        num_blocks, pos = self._read_number(hdr_bytes, pos)
        num_entries, pos = self._read_number(hdr_bytes, pos)
        if self._version >= 2.0:
            key_block_info_decomp_size, pos = self._read_number(hdr_bytes, pos)
        else:
            key_block_info_decomp_size = 0
        key_block_info_size, pos = self._read_number(hdr_bytes, pos)
        key_block_size, pos = self._read_number(hdr_bytes, pos)

        if self._version >= 2.0:
            _checksum = f.read(4)

        key_block_info_raw = f.read(key_block_info_size)
        if len(key_block_info_raw) < key_block_info_size:
            raise MDXError("MDict 关键词块索引信息不完整。")

        key_blocks_start_offset = f.tell()
        record_section_offset = key_blocks_start_offset + key_block_size

        key_block_info = self._decode_key_block_info(
            key_block_info_raw,
            key_block_info_decomp_size,
            num_blocks,
        )

        # Build compact per-block offset table
        file_off = key_blocks_start_offset
        for first_kw, last_kw, comp_size, decomp_size in key_block_info:
            f_low = first_kw.strip().lower()
            l_low = last_kw.strip().lower()
            self._key_blocks.append((file_off, comp_size, decomp_size, f_low, l_low))
            self._key_block_firsts.append(f_low)
            file_off += comp_size

        low_sorted = len(self._key_block_firsts) > 0 and all(
            self._key_block_firsts[i] <= self._key_block_firsts[i + 1]
            for i in range(len(self._key_block_firsts) - 1)
        )

        # Use zero-RAM on-demand key-block bisect for all large sorted MDX files & all sorted MDD files!
        if low_sorted and (self._is_mdd or num_entries > self._ON_DEMAND_ENTRY_THRESHOLD):
            self._on_demand_keys = True
            return num_entries, record_section_offset

        # Tiny or unsorted files: build in-memory index (<=20k entries uses <4 MB)
        self._on_demand_keys = False
        key_blocks_raw = f.read(key_block_size)
        if len(key_blocks_raw) < key_block_size:
            raise MDXError("MDict 关键词数据块不完整。")

        flat_keys: list[tuple[int, str]] = []
        cursor = 0
        for _first_kw, _last_kw, comp_size, decomp_size in key_block_info:
            block_raw = key_blocks_raw[cursor : cursor + comp_size]
            cursor += comp_size
            block = _decompress_block(block_raw, decomp_size)
            flat_keys.extend(self._split_key_block(block))

        total = len(flat_keys)
        for idx, (rec_start, kw) in enumerate(flat_keys):
            rec_end = flat_keys[idx + 1][0] if idx + 1 < total else -1
            if not kw:
                continue
            self._key_index.setdefault(kw, []).append((rec_start, rec_end))
            norm = (
                kw.lower()
                if self._is_mdd
                else katakana_to_hiragana(kw, keep_prolonged=False).lower()
            )
            if norm:
                bucket = self._norm_index.setdefault(norm, [])
                if kw not in bucket:
                    bucket.append(kw)

        return num_entries, record_section_offset

    def _decode_key_block_info(
        self,
        raw: bytes,
        decomp_size: int,
        num_blocks: int,
    ) -> list[tuple[str, str, int, int]]:
        if self._version >= 2.0:
            if len(raw) < 8:
                raise MDXError("MDict v2 关键词索引块格式错误。")
            header = raw[:8]
            payload = raw[8:]
            if self._encrypted & 2:
                key = _ripemd128(raw[4:8] + b"\x95\x36\x00\x00")
                payload = _fast_decrypt(payload, key)
            data = _decompress_block(header + payload, decomp_size)
        else:
            data = raw

        info: list[tuple[str, str, int, int]] = []
        pos = 0
        text_term = 1 if self._version >= 2.0 else 0
        is_utf16 = self._encoding == "utf-16-le"
        char_width = 2 if is_utf16 else 1
        size_fmt = ">H" if self._version >= 2.0 else ">B"
        size_len = 2 if self._version >= 2.0 else 1

        for _ in range(num_blocks):
            if pos >= len(data):
                break
            # number of entries in this key block
            _entries_in_block, pos = self._read_number(data, pos)
            # first keyword
            first_len = struct.unpack_from(size_fmt, data, pos)[0]
            pos += size_len
            first_bytes = data[pos : pos + first_len * char_width]
            first_kw = first_bytes.decode(self._encoding, errors="replace")
            pos += (first_len + text_term) * char_width
            # last keyword
            last_len = struct.unpack_from(size_fmt, data, pos)[0]
            pos += size_len
            last_bytes = data[pos : pos + last_len * char_width]
            last_kw = last_bytes.decode(self._encoding, errors="replace")
            pos += (last_len + text_term) * char_width
            # compressed & decompressed block sizes
            comp_size, pos = self._read_number(data, pos)
            block_decomp_size, pos = self._read_number(data, pos)
            info.append((first_kw, last_kw, comp_size, block_decomp_size))
        return info

    def _split_key_block(self, block: bytes) -> list[tuple[int, str]]:
        is_utf16 = self._encoding == "utf-16-le"
        delimiter = b"\x00\x00" if is_utf16 else b"\x00"
        delim_width = 2 if is_utf16 else 1

        items: list[tuple[int, str]] = []
        pos = 0
        blen = len(block)
        while pos + self._number_width < blen:
            rec_id, pos = self._read_number(block, pos)
            if is_utf16:
                end = pos
                while end + 1 < blen and not (block[end] == 0 and block[end + 1] == 0):
                    end += 2
            else:
                end = block.find(delimiter, pos)
                if end == -1:
                    end = blen
            raw_kw = block[pos:end]
            pos = end + delim_width
            kw = raw_kw.decode(self._encoding, errors="replace").strip()
            items.append((rec_id, kw))
        return items

    def _read_key_block_entries(self, block_idx: int) -> list[tuple[int, str]]:
        """Read and decompress a single key block on demand (with tiny LRU cache)."""
        with self._lock:
            cached = self._key_block_cache.get(block_idx)
            if cached is not None:
                self._key_block_cache.move_to_end(block_idx)
                return cached

            file_off, comp_size, decomp_size, _f_low, _l_low = self._key_blocks[block_idx]
            fh = self._ensure_fh()
            fh.seek(file_off)
            raw = fh.read(comp_size)
            entries = self._split_key_block(_decompress_block(raw, decomp_size))
            self._key_block_cache[block_idx] = entries
            if len(self._key_block_cache) > self._key_block_cache_size:
                evicted_idx, _ = self._key_block_cache.popitem(last=False)
                self._key_block_index_cache.pop(evicted_idx, None)
            return entries

    def _get_key_block_lower_index(self, block_idx: int) -> tuple[list[tuple[int, str]], dict[str, list[int]]]:
        with self._lock:
            entries = self._read_key_block_entries(block_idx)
            idx_map = self._key_block_index_cache.get(block_idx)
            if idx_map is not None:
                self._key_block_index_cache.move_to_end(block_idx)
                return entries, idx_map
            idx_map = {}
            for j, (_rec_start, kw) in enumerate(entries):
                idx_map.setdefault(kw.lower(), []).append(j)
            self._key_block_index_cache[block_idx] = idx_map
            if len(self._key_block_index_cache) > self._key_block_cache_size:
                self._key_block_index_cache.popitem(last=False)
            return entries, idx_map

    def _get_next_block_first_rec_id(self, next_block_idx: int) -> int:
        if next_block_idx >= len(self._key_blocks):
            return -1
        entries = self._read_key_block_entries(next_block_idx)
        return entries[0][0] if entries else -1

    def _candidate_key_blocks_for(self, target_low: str) -> list[int]:
        """Return 1-3 key block indices that could contain ``target_low``, short-circuiting out-of-range misses."""
        n = len(self._key_block_firsts)
        if n == 0:
            return []
        # Fast out-of-range rejection (e.g. English query against a Japanese MDX dict or vice versa)
        if target_low < self._key_blocks[0][3] or target_low > self._key_blocks[-1][4]:
            return []
        idx = bisect.bisect_right(self._key_block_firsts, target_low) - 1
        cands: list[int] = []
        if idx >= 0:
            # Include previous block when boundary keys share lowercase prefix/ties
            if idx > 0 and self._key_blocks[idx - 1][4] >= target_low:
                cands.append(idx - 1)
            if self._key_blocks[idx][4] >= target_low:
                cands.append(idx)
        if idx + 1 < n and self._key_blocks[idx + 1][3] <= target_low <= self._key_blocks[idx + 1][4]:
            cands.append(idx + 1)
        return cands

    def _find_ranges_on_demand(
        self,
        key: str,
        *,
        case_sensitive: bool = False,
    ) -> list[tuple[str, int, int]]:
        """Locate ``(matched_kw, rec_start, rec_end)`` via key-block bisect + O(1) block dict."""
        target = key.strip()
        if not target:
            return []
        target_low = target.lower()

        exact_hits: list[tuple[str, int, int]] = []
        ci_hits: list[tuple[str, int, int]] = []

        for b_idx in self._candidate_key_blocks_for(target_low):
            entries, idx_map = self._get_key_block_lower_index(b_idx)
            positions = idx_map.get(target_low)
            if not positions:
                continue
            total = len(entries)
            for j in positions:
                rec_start, kw = entries[j]
                rec_end = (
                    entries[j + 1][0]
                    if j + 1 < total
                    else self._get_next_block_first_rec_id(b_idx + 1)
                )
                if kw == target:
                    exact_hits.append((kw, rec_start, rec_end))
                elif not case_sensitive:
                    ci_hits.append((kw, rec_start, rec_end))

        return exact_hits if exact_hits else ci_hits

    def _read_record_header(self, f: Any) -> None:
        hdr = f.read(4 * self._number_width)
        if len(hdr) < 4 * self._number_width:
            raise MDXError("MDict 词条记录区头信息不完整。")

        pos = 0
        num_record_blocks, pos = self._read_number(hdr, pos)
        _num_entries, pos = self._read_number(hdr, pos)
        rec_block_info_size, pos = self._read_number(hdr, pos)
        _rec_block_total_size, pos = self._read_number(hdr, pos)

        info_bytes = f.read(rec_block_info_size)
        if len(info_bytes) < rec_block_info_size:
            raise MDXError("MDict 词条记录块索引不完整。")

        data_start = f.tell()
        file_offset = data_start
        decomp_offset = 0
        ipos = 0
        for _ in range(num_record_blocks):
            comp_size, ipos = self._read_number(info_bytes, ipos)
            decomp_size, ipos = self._read_number(info_bytes, ipos)
            self._rec_decomp_starts.append(decomp_offset)
            self._rec_blocks.append((file_offset, comp_size, decomp_size))
            file_offset += comp_size
            decomp_offset += decomp_size

    # ------------------------------------------------------------------
    # On-demand Record Reading
    # ------------------------------------------------------------------

    def _read_record_block(self, block_idx: int) -> bytes:
        with self._lock:
            cached = self._block_cache.get(block_idx)
            if cached is not None:
                self._block_cache.move_to_end(block_idx)
                return cached

            file_offset, comp_size, decomp_size = self._rec_blocks[block_idx]
            fh = self._ensure_fh()
            fh.seek(file_offset)
            raw_block = fh.read(comp_size)
            data = _decompress_block(raw_block, decomp_size)

            self._block_cache[block_idx] = data
            if len(self._block_cache) > self._block_cache_size:
                self._block_cache.popitem(last=False)
            return data

    def _read_record_bytes(self, rec_start: int, rec_end: int) -> bytes:
        if not self._rec_decomp_starts:
            return b""
        block_idx = bisect.bisect_right(self._rec_decomp_starts, rec_start) - 1
        if block_idx < 0 or block_idx >= len(self._rec_blocks):
            return b""

        block_start = self._rec_decomp_starts[block_idx]
        block_data = self._read_record_block(block_idx)
        rel_start = rec_start - block_start
        if rec_end == -1:
            rel_end = len(block_data)
        else:
            rel_end = min(len(block_data), rec_end - block_start)

        if rel_start < 0 or rel_start >= len(block_data):
            return b""
        return block_data[rel_start:rel_end]


class MDXReader(_BaseMDictReader):
    """Direct on-demand reader for MDict (.mdx) v1.2 and v2.0 dictionary files."""

    def __init__(self, path: Path | str, block_cache_size: int = 12) -> None:
        super().__init__(path, is_mdd=False, block_cache_size=block_cache_size)

    def _read_record_text(self, rec_start: int, rec_end: int) -> str:
        raw = self._read_record_bytes(rec_start, rec_end)
        if not raw:
            return ""
        if self._encoding == "utf-16-le":
            while len(raw) >= 2 and raw[-2:] == b"\x00\x00":
                raw = raw[:-2]
        else:
            raw = raw.rstrip(b"\x00")
        return raw.decode(self._encoding, errors="replace").strip()

    def lookup_exact(self, word: str, _depth: int = 0) -> list[dict[str, Any]]:
        """Look up exact headword directly from the .mdx file (follows @@@LINK)."""
        if not word or _depth > 4:
            return []

        matched_word = word
        ranges: list[tuple[int, int]] = []
        if self._on_demand_keys:
            hits = self._find_ranges_on_demand(word, case_sensitive=self._key_case_sensitive)
            if hits:
                matched_word = hits[0][0]
                ranges = [(rs, re_) for _kw, rs, re_ in hits]
        else:
            found = self._key_index.get(word)
            if not found and not self._key_case_sensitive:
                for cand_kw in self._norm_index.get(word.lower(), ()):
                    if cand_kw.lower() == word.lower():
                        found = self._key_index.get(cand_kw)
                        if found:
                            matched_word = cand_kw
                            break
            if found:
                ranges = list(found)

        if not ranges:
            return []

        word = matched_word
        results: list[dict[str, Any]] = []
        seen_html: set[str] = set()
        for rec_start, rec_end in ranges:
            raw_html = self._read_record_text(rec_start, rec_end)
            if not raw_html:
                continue
            redirect = _LINK_REDIRECT_RE.match(raw_html.strip())
            if redirect:
                target = redirect.group(1).strip()
                if target and target != word:
                    logger.debug(
                        "[MDX:%s] @@@LINK 跳转: %r -> %r",
                        self.metadata.title,
                        word,
                        target,
                    )
                    for linked in self.lookup_exact(target, _depth=_depth + 1):
                        # If target is formatted like "ちゅうごく【中国】" wrapping the queried
                        # headword, expose the clean headword "中国" so lookup matching succeeds.
                        linked_copy = dict(linked)
                        if f"【{word}】" in linked_copy["expression"] or f"〔{word}〕" in linked_copy["expression"]:
                            linked_copy["expression"] = word
                        if linked_copy["html"] not in seen_html:
                            seen_html.add(linked_copy["html"])
                            results.append(linked_copy)
                continue

            plain_lines, safe_html = sanitize_mdx_html(raw_html)
            if safe_html in seen_html:
                continue
            seen_html.add(safe_html)
            plain_joined = "\n".join(plain_lines)
            reading = extract_mdx_reading(word, raw_html, plain_joined)
            results.append(
                {
                    "expression": word,
                    "reading": reading,
                    "glossary_text": plain_lines[:12],
                    "glossary_html": safe_html,
                    "html": safe_html,
                }
            )
        return results

    def lookup_by_kana(self, kana_hira: str) -> list[dict[str, Any]]:
        """Look up entries whose headword matches normalized hiragana or katakana."""
        norm = katakana_to_hiragana(kana_hira, keep_prolonged=False).lower()
        if not norm:
            return []
        if self._on_demand_keys:
            results: list[dict[str, Any]] = []
            seen_html: set[str] = set()
            candidates = [norm]
            kata = _hiragana_to_katakana(norm)
            if kata != norm:
                candidates.append(kata)
            for cand in candidates:
                for hit in self.lookup_exact(cand):
                    h = hit.get("html", "")
                    if h not in seen_html:
                        seen_html.add(h)
                        results.append(hit)
            return results

        keywords = self._norm_index.get(norm, ())
        results = []
        for kw in keywords[:8]:
            results.extend(self.lookup_exact(kw))
        return results


class MDDReader(_BaseMDictReader):
    """Low-memory on-demand binary resource reader for MDict ``.mdd`` files (audio/images)."""

    def __init__(self, path: Path | str, block_cache_size: int = 2) -> None:
        super().__init__(path, is_mdd=True, block_cache_size=block_cache_size, key_block_cache_size=4)

    @staticmethod
    def normalize_resource_key(uri_or_key: str) -> str:
        """Convert ``sound://foo/bar.mp3`` or ``foo/bar.mp3`` to MDict key ``\\foo\\bar.mp3``."""
        raw = (uri_or_key or "").strip()
        if not raw:
            return ""
        raw = re.sub(r"^(?:sound|entry)://", "", raw, flags=re.IGNORECASE)
        raw = raw.split("#", 1)[0].split("?", 1)[0].strip()
        if not raw:
            return ""
        raw = raw.replace("/", "\\")
        if not raw.startswith("\\"):
            raw = "\\" + raw
        return raw

    def lookup_resource(self, uri_or_key: str) -> bytes | None:
        """Return raw resource bytes (e.g. MP3/WAV audio) for a ``sound://`` URI or MDD key."""
        key = self.normalize_resource_key(uri_or_key)
        if not key:
            return None

        ranges: list[tuple[int, int]] = []
        if self._on_demand_keys:
            hits = self._find_ranges_on_demand(key, case_sensitive=False)
            if hits:
                ranges = [(rs, re_) for _kw, rs, re_ in hits]
        else:
            found = self._key_index.get(key)
            if not found:
                for cand_kw in self._norm_index.get(key.lower(), ()):
                    found = self._key_index.get(cand_kw)
                    if found:
                        break
            if found:
                ranges = list(found)

        for rec_start, rec_end in ranges:
            data = self._read_record_bytes(rec_start, rec_end)
            if data:
                return data
        return None
