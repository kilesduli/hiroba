"""Pure-Python direct reader for MDict (.mdx / .mdd) v1.2 / v2.0 dictionaries."""

from __future__ import annotations

import bisect
import html
import logging
import re
import struct
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hiroba.mdx.compression import (
    MDXError,
    _decompress_block,
    _fast_decrypt,
    _ripemd128,
)
from hiroba.mdx.html_sanitize import extract_mdx_reading, sanitize_mdx_html
from hiroba.yomitan.furigana import hiragana_to_katakana, katakana_to_hiragana

logger = logging.getLogger(__name__)

_ATTR_RE = re.compile(r'(\w+)=(?:"([^"]*)"|\'([^\']*)\')')
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LINK_REDIRECT_RE = re.compile(r"^@@@LINK=(.+)$", re.IGNORECASE)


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
        self._closed: bool = False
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

    @property
    def is_closed(self) -> bool:
        return self._closed

    def _ensure_fh(self) -> Any:
        with self._lock:
            if self._closed:
                raise MDXError(f"MDict reader is closed: {self.path}")
            if self._fh is None or self._fh.closed:
                self._fh = self.path.open("rb")
            return self._fh

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
            self._block_cache.clear()
            self._key_block_cache.clear()
            self._key_block_index_cache.clear()

    def sample_headwords(self, limit: int = 60) -> list[str]:
        """Return up to ``limit`` representative headwords for language classification."""
        if limit <= 0 or self._closed:
            return []
        if not self._on_demand_keys:
            return list(self._key_index.keys())[:limit]
        num_blocks = len(self._key_blocks)
        if num_blocks == 0:
            return []

        samples: list[str] = []
        if num_blocks == 1:
            block_plan = [(0, limit)]
        else:
            half = max(1, limit // 2)
            block_plan = [(0, half), (num_blocks // 2, limit)]

        visited: set[int] = set()
        for b_idx, cap in block_plan:
            if b_idx in visited:
                continue
            visited.add(b_idx)
            for _rec_start, kw in self._read_key_block_entries(b_idx):
                if kw:
                    samples.append(kw)
                    if len(samples) >= cap:
                        break
            if len(samples) >= limit:
                return samples[:limit]

        for b_idx in range(num_blocks):
            if b_idx in visited:
                continue
            for _rec_start, kw in self._read_key_block_entries(b_idx):
                if kw:
                    samples.append(kw)
                    if len(samples) >= limit:
                        return samples[:limit]
        return samples[:limit]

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
            _entries_in_block, pos = self._read_number(data, pos)
            first_len = struct.unpack_from(size_fmt, data, pos)[0]
            pos += size_len
            first_bytes = data[pos : pos + first_len * char_width]
            first_kw = first_bytes.decode(self._encoding, errors="replace")
            pos += (first_len + text_term) * char_width
            last_len = struct.unpack_from(size_fmt, data, pos)[0]
            pos += size_len
            last_bytes = data[pos : pos + last_len * char_width]
            last_kw = last_bytes.decode(self._encoding, errors="replace")
            pos += (last_len + text_term) * char_width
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
            if self._closed:
                return []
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
            if self._closed:
                return [], {}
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
        if self._closed:
            return []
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
            if self._closed:
                return b""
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
        if self._closed or not self._rec_decomp_starts or rec_start < 0:
            return b""
        if rec_end != -1 and rec_end <= rec_start:
            return b""

        block_idx = bisect.bisect_right(self._rec_decomp_starts, rec_start) - 1
        if block_idx < 0 or block_idx >= len(self._rec_blocks):
            return b""

        chunks: list[bytes] = []
        cur_offset = rec_start
        num_blocks = len(self._rec_blocks)

        while block_idx < num_blocks:
            block_start = self._rec_decomp_starts[block_idx]
            block_data = self._read_record_block(block_idx)
            if not block_data:
                break
            rel_start = cur_offset - block_start
            if rel_start < 0 or rel_start >= len(block_data):
                break

            if rec_end == -1:
                chunks.append(block_data[rel_start:])
                cur_offset = block_start + len(block_data)
                block_idx += 1
                continue

            rel_end = min(len(block_data), rec_end - block_start)
            if rel_end > rel_start:
                chunks.append(block_data[rel_start:rel_end])
            cur_offset = block_start + rel_end
            if cur_offset >= rec_end:
                break
            block_idx += 1

        if not chunks:
            return b""
        if len(chunks) == 1:
            return chunks[0]
        return b"".join(chunks)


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
        if self._closed or not word or _depth > 4:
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
        if self._closed:
            return []
        norm = katakana_to_hiragana(kana_hira, keep_prolonged=False).lower()
        if not norm:
            return []
        if self._on_demand_keys:
            results: list[dict[str, Any]] = []
            seen_html: set[str] = set()
            hira_keep = katakana_to_hiragana(kana_hira, keep_prolonged=True).lower()
            kata_keep = hiragana_to_katakana(hira_keep)
            kata_norm = hiragana_to_katakana(norm)
            candidates: list[str] = []
            for cand in (kana_hira.strip(), hira_keep, kata_keep, norm, kata_norm):
                if cand and cand not in candidates:
                    candidates.append(cand)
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
        if self._closed:
            return None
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


__all__ = [
    "MDDReader",
    "MDXError",
    "MDXMetadata",
    "MDXReader",
    "_fast_decrypt",
    "_ripemd128",
    "extract_mdx_reading",
    "find_sibling_mdd_files",
    "sanitize_mdx_html",
]
