"""Unit tests for direct MDict (.mdx) reading and unified Hiroba dictionary lookup."""

from __future__ import annotations

import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from hiroba.mdx.reader import MDXError, MDXReader, _fast_decrypt, _ripemd128
from hiroba.yomitan import DictionaryDatabase, YomitanLookupEngine


def _fast_encrypt(data: bytes, key: bytes) -> bytes:
    """Inverse of MDict v2.0 _fast_decrypt (for generating realistic encrypted .mdx test fixtures)."""
    b = bytearray(data)
    prev = 0x36
    klen = len(key)
    for i in range(len(b)):
        t = b[i] ^ prev ^ (i & 0xFF) ^ key[i % klen]
        enc = ((t << 4) | (t >> 4)) & 0xFF
        prev = enc
        b[i] = enc
    return bytes(b)


def _pack_mdx_block(data: bytes, comp_type: int = 2) -> bytes:
    checksum = struct.pack(">I", zlib.adler32(data) & 0xFFFFFFFF)
    if comp_type == 0:
        return b"\x00\x00\x00\x00" + checksum + data
    if comp_type == 2:
        return b"\x02\x00\x00\x00" + checksum + zlib.compress(data)
    raise ValueError(f"Unsupported comp_type {comp_type}")


def build_mdx_v2(
    path: Path,
    entries: list[tuple[str, str]],
    *,
    title: str = "大辞林 第四版 (MDX)",
    description: str = "Test Japanese MDX dictionary",
    encrypted_key_info: bool = False,
    comp_type: int = 2,
    record_block_size: int | None = None,
) -> Path:
    """Write a spec-compliant MDict v2.0 .mdx binary file."""
    enc_flag = "2" if encrypted_key_info else "0"
    header_xml = (
        f'<Dictionary GeneratedByEngineVersion="2.0" RequiredEngineVersion="2.0" '
        f'Encrypted="{enc_flag}" Encoding="UTF-8" Format="Html" '
        f'KeyCaseSensitive="No" Title="{title}" Description="{description}"/>\x00'
    )
    header_bytes = header_xml.encode("utf-16-le")
    header_adler = struct.pack("<I", zlib.adler32(header_bytes) & 0xFFFFFFFF)

    # Build record data and track offsets
    rec_raw = bytearray()
    key_entries: list[tuple[int, str]] = []
    for kw, definition in entries:
        key_entries.append((len(rec_raw), kw))
        rec_raw.extend(definition.encode("utf-8") + b"\x00")

    rec_raw_bytes = bytes(rec_raw)
    if record_block_size and record_block_size > 0:
        raw_chunks = [
            rec_raw_bytes[i : i + record_block_size]
            for i in range(0, len(rec_raw_bytes), record_block_size)
        ]
    else:
        raw_chunks = [rec_raw_bytes]

    rec_blocks_packed = bytearray()
    rec_block_info = bytearray()
    for chunk in raw_chunks:
        packed = _pack_mdx_block(chunk, comp_type=comp_type)
        rec_blocks_packed.extend(packed)
        rec_block_info.extend(struct.pack(">QQ", len(packed), len(chunk)))

    # Build single key block
    kb_raw = bytearray()
    for rec_off, kw in key_entries:
        kb_raw.extend(struct.pack(">Q", rec_off))
        kb_raw.extend(kw.encode("utf-8") + b"\x00")
    kb_raw_bytes = bytes(kb_raw)
    kb_packed = _pack_mdx_block(kb_raw_bytes, comp_type=comp_type)

    # Build key block info
    first_kw = key_entries[0][1].encode("utf-8")
    last_kw = key_entries[-1][1].encode("utf-8")
    kbi_raw = (
        struct.pack(">Q", len(key_entries))
        + struct.pack(">H", len(first_kw))
        + first_kw
        + b"\x00"
        + struct.pack(">H", len(last_kw))
        + last_kw
        + b"\x00"
        + struct.pack(">QQ", len(kb_packed), len(kb_raw_bytes))
    )
    kbi_packed = _pack_mdx_block(kbi_raw, comp_type=2)
    if encrypted_key_info:
        key = _ripemd128(kbi_packed[4:8] + b"\x95\x36\x00\x00")
        kbi_packed = kbi_packed[:8] + _fast_encrypt(kbi_packed[8:], key)

    # Key section header (5 x uint64 + adler32)
    key_hdr = struct.pack(
        ">QQQQQ",
        1,  # num_blocks
        len(key_entries),  # num_entries
        len(kbi_raw),  # key_block_info_decomp_size
        len(kbi_packed),  # key_block_info_size
        len(kb_packed),  # key_block_size
    )
    key_hdr_adler = struct.pack(">I", zlib.adler32(key_hdr) & 0xFFFFFFFF)

    # Record section header (4 x uint64)
    rec_hdr = struct.pack(
        ">QQQQ",
        len(raw_chunks),  # num_record_blocks
        len(key_entries),
        len(rec_block_info),
        len(rec_blocks_packed),
    )

    with path.open("wb") as f:
        f.write(struct.pack(">I", len(header_bytes)))
        f.write(header_bytes)
        f.write(header_adler)
        f.write(key_hdr)
        f.write(key_hdr_adler)
        f.write(kbi_packed)
        f.write(kb_packed)
        f.write(rec_hdr)
        f.write(rec_block_info)
        f.write(rec_blocks_packed)

    return path


class TestMDXDirectReader(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ripemd128_and_fast_decrypt_roundtrip(self) -> None:
        # Standard RIPEMD-128 test vector for empty string
        self.assertEqual(_ripemd128(b"").hex(), "cdf26213a150dc3ecb610f18f6b38b46")
        key = _ripemd128(b"testkey")
        sample = b"hello mdx v2 encrypted index payload 12345"
        self.assertEqual(_fast_decrypt(_fast_encrypt(sample, key), key), sample)

    def test_mdx_v2_encrypted_redirect_and_reading_extraction(self) -> None:
        mdx_path = build_mdx_v2(
            self.tmp / "daijirin.mdx",
            [
                ("中国", '<div><span class="reading">ちゅうごく</span> 【中国】 中華人民共和国。</div>'),
                ("人", "<div>じん【人】 接尾語。国籍・出身を表す。</div>"),
                ("食べる", "<div>たべる【食べる】 食物をかんで飲み込む。<script>alert(1)</script></div>"),
                ("食う", "@@@LINK=食べる"),
            ],
            encrypted_key_info=True,
        )

        reader = MDXReader(mdx_path)
        try:
            self.assertEqual(reader.metadata.title, "大辞林 第四版 (MDX)")
            self.assertEqual(reader.entry_count, 4)

            hits = reader.lookup_exact("中国")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["reading"], "ちゅうごく")
            self.assertIn("中華人民共和国", " ".join(hits[0]["glossary_text"]))

            # @@@LINK redirect + XSS script stripping
            linked = reader.lookup_exact("食う")
            self.assertEqual(len(linked), 1)
            self.assertEqual(linked[0]["expression"], "食べる")
            self.assertEqual(linked[0]["reading"], "たべる")
            self.assertNotIn("<script>", linked[0]["glossary_html"])
        finally:
            reader.close()

    def test_direct_mdx_in_database_and_compound_decomposition(self) -> None:
        mdx_path = build_mdx_v2(
            self.tmp / "jp_dict.mdx",
            [
                ("中国", "<div>ちゅうごく【中国】 China; 中国</div>"),
                ("人", "<div>じん【人】 suffix; 国籍后缀 (-ian)</div>"),
                ("食べる", "<div>たべる【食べる】 to eat</div>"),
            ],
            title="明鏡国語辞典",
        )

        db = DictionaryDatabase(self.tmp / "dicts.db")
        try:
            info = db.add_mdx(mdx_path)
            self.assertEqual(info.source_type, "mdx")
            self.assertEqual(info.source_path, str(mdx_path.resolve()))
            self.assertEqual(info.title, "明鏡国語辞典")
            self.assertEqual(info.term_count, 3)

            # Confirm definitions were NOT copied into SQLite terms table
            with db._lock:
                term_rows = db._conn.execute("SELECT COUNT(*) FROM terms").fetchone()[0]
            self.assertEqual(term_rows, 0)

            engine = YomitanLookupEngine(db)

            # Exact lookup directly from .mdx
            res_exact = engine.lookup("中国")
            self.assertEqual(len(res_exact.exact_entries), 1)
            self.assertEqual(res_exact.exact_entries[0].dictionary, "明鏡国語辞典")
            self.assertEqual(res_exact.suggested_reading, "ちゅうごく")

            # Compound decomposition directly from .mdx!
            res_comp = engine.lookup("中国人")
            self.assertTrue(res_comp.is_compound_fallback)
            self.assertEqual([c.text for c in res_comp.components], ["中国", "人"])
            self.assertEqual(res_comp.suggested_reading, "ちゅうごくじん")

            # Hover prefix scan directly from .mdx!
            res_hover = engine.lookup_sentence_prefix("中国人です。", 0)
            self.assertEqual(res_hover.query, "中国人")
            self.assertEqual(res_hover.suggested_reading, "ちゅうごくじん")

            # Disabling MDX dictionary stops returning hits
            db.set_enabled(info.id, False)
            self.assertEqual(engine.lookup("中国").exact_entries, [])
        finally:
            db.close()

    def test_scan_mdx_directory_recursive_and_idempotent(self) -> None:
        sub1 = self.tmp / "dicts" / "jp_a"
        sub2 = self.tmp / "dicts" / "jp_b"
        sub1.mkdir(parents=True)
        sub2.mkdir(parents=True)

        build_mdx_v2(sub1 / "dict_a.mdx", [("中国", "<div>ちゅうごく【中国】 China</div>")], title="词典A")
        build_mdx_v2(sub2 / "dict_b.MDX", [("人", "<div>じん【人】 suffix (-ian)</div>")], title="词典B")
        # Include one corrupt .mdx to ensure scanning continues cleanly
        (sub2 / "broken.mdx").write_bytes(b"not-a-valid-mdx")

        db = DictionaryDatabase(self.tmp / "scan.db")
        try:
            mounted, errors = db.scan_mdx_directory(self.tmp / "dicts", recursive=True)
            self.assertEqual(len(mounted), 2)
            self.assertEqual(len(errors), 1)
            self.assertEqual({d.title for d in mounted}, {"词典A", "词典B"})

            # Re-scanning the same directory does NOT duplicate rows
            mounted2, errors2 = db.scan_mdx_directory(self.tmp / "dicts", recursive=True)
            self.assertEqual(len(mounted2), 2)
            self.assertEqual(len(errors2), 1)
            self.assertEqual(len(db.list_dictionaries()), 2)

            # Still 0 terms copied into SQLite
            with db._lock:
                self.assertEqual(db._conn.execute("SELECT COUNT(*) FROM terms").fetchone()[0], 0)

            # Cross-MDX compound decomposition across both scanned dictionaries!
            engine = YomitanLookupEngine(db)
            res = engine.lookup("中国人")
            self.assertTrue(res.is_compound_fallback)
            self.assertEqual(res.suggested_reading, "ちゅうごくじん")
        finally:
            db.close()

    def test_mdx_bracketed_link_and_productive_suffix_beats_kunibito(self) -> None:
        """Regression: 小学館日中辞典 style '中国' -> '@@@LINK=ちゅうごく【中国】' + '国人' -> 'くにびと'."""
        mdx_path = build_mdx_v2(
            self.tmp / "shogakukan.mdx",
            [
                ("中国", "@@@LINK=ちゅうごく【中国】"),
                ("ちゅうごく【中国】", "<div>ちゅうごく【中国】 〈地名〉中国</div>"),
                ("国人", "@@@LINK=くにびと【国人】"),
                ("くにびと【国人】", "<div>くにびと【国人】 本国人</div>"),
                ("中", "<div>☞ -じゅう【中】</div>"),
                ("人", "<div>☞ -にん【人】</div>"),
            ],
            title="小学館日中辞典",
        )
        # Second dictionary (lower priority) supplies real kana reading for 人
        mdx_2 = build_mdx_v2(
            self.tmp / "meikyou.mdx",
            [
                ("人", "<div>じん【人】 suffix; 国籍后缀 (-ian)</div>"),
            ],
            title="明鏡辞典",
        )

        db = DictionaryDatabase(self.tmp / "reg.db")
        try:
            db.add_mdx(mdx_path)
            db.add_mdx(mdx_2)
            engine = YomitanLookupEngine(db)
            res = engine.lookup("中国人")
            self.assertTrue(res.is_compound_fallback)
            self.assertEqual([c.text for c in res.components], ["中国", "人"])
            self.assertEqual(res.suggested_reading, "ちゅうごくじん")
            self.assertEqual(res.suggested_furigana, "中国[ちゅうごく] 人[じん]")
        finally:
            db.close()

    def test_missing_mdx_raises(self) -> None:
        with self.assertRaises(MDXError):
            MDXReader(self.tmp / "nonexistent.mdx")

    def test_mdd_binary_audio_extraction_and_sibling_discovery(self) -> None:
        from hiroba.mdx.reader import MDDReader, find_sibling_mdd_files

        def build_mdd_v2(path: Path, items: list[tuple[str, bytes]]) -> Path:
            header_xml = (
                '<Library_Data GeneratedByEngineVersion="2.0" RequiredEngineVersion="2.0" '
                'Encrypted="0" Encoding="" Format="" KeyCaseSensitive="No"/>\x00'
            )
            header_bytes = header_xml.encode("utf-16-le")
            header_adler = struct.pack("<I", zlib.adler32(header_bytes) & 0xFFFFFFFF)

            sorted_items = sorted(items, key=lambda kv: kv[0].lower())
            rec_raw = bytearray()
            key_entries: list[tuple[int, str]] = []
            for key, blob in sorted_items:
                key_entries.append((len(rec_raw), key))
                rec_raw.extend(blob)
            rec_raw_bytes = bytes(rec_raw)
            rec_block = _pack_mdx_block(rec_raw_bytes, comp_type=2)
            rec_block_info = struct.pack(">QQ", len(rec_block), len(rec_raw_bytes))

            kb_raw = bytearray()
            for rec_off, key in key_entries:
                kb_raw.extend(struct.pack(">Q", rec_off))
                kb_raw.extend(key.encode("utf-16-le") + b"\x00\x00")
            kb_raw_bytes = bytes(kb_raw)
            kb_packed = _pack_mdx_block(kb_raw_bytes, comp_type=2)

            first_kw = key_entries[0][1]
            last_kw = key_entries[-1][1]
            kbi_raw = (
                struct.pack(">Q", len(key_entries))
                + struct.pack(">H", len(first_kw))
                + first_kw.encode("utf-16-le")
                + b"\x00\x00"
                + struct.pack(">H", len(last_kw))
                + last_kw.encode("utf-16-le")
                + b"\x00\x00"
                + struct.pack(">QQ", len(kb_packed), len(kb_raw_bytes))
            )
            kbi_packed = _pack_mdx_block(kbi_raw, comp_type=2)

            key_hdr = struct.pack(
                ">QQQQQ", 1, len(key_entries), len(kbi_raw), len(kbi_packed), len(kb_packed)
            )
            key_hdr_adler = struct.pack(">I", zlib.adler32(key_hdr) & 0xFFFFFFFF)
            rec_hdr = struct.pack(">QQQQ", 1, len(key_entries), len(rec_block_info), len(rec_block))

            with path.open("wb") as f:
                f.write(struct.pack(">I", len(header_bytes)))
                f.write(header_bytes)
                f.write(header_adler)
                f.write(key_hdr)
                f.write(key_hdr_adler)
                f.write(kbi_packed)
                f.write(kb_packed)
                f.write(rec_hdr)
                f.write(rec_block_info)
                f.write(rec_block)
            return path

        mdx_path = build_mdx_v2(
            self.tmp / "oald.mdx",
            [("pretend", '<div class="entry"><a href="sound://pretend__us_1.mp3">US</a></div>')],
            title="OALD Test",
        )
        fake_mp3 = b"\xff\xfb\x90\xc4" + b"FAKE_MP3_AUDIO_BYTES"
        build_mdd_v2(self.tmp / "oald.mdd", [("\\style.css", b"body{}")])
        mdd1 = build_mdd_v2(
            self.tmp / "oald.1.mdd",
            [("\\pretend__us_1.mp3", fake_mp3), ("\\zebra.mp3", b"ZEBRA")],
        )

        siblings = find_sibling_mdd_files(mdx_path)
        self.assertEqual([p.name for p in siblings], ["oald.mdd", "oald.1.mdd"])

        reader = MDDReader(mdd1)
        self.assertTrue(reader._on_demand_keys)
        self.assertEqual(reader.lookup_resource("sound://pretend__us_1.mp3"), fake_mp3)
        self.assertEqual(reader.lookup_resource("PRETEND__US_1.MP3"), fake_mp3)
        self.assertIsNone(reader.lookup_resource("sound://missing.mp3"))

        db = DictionaryDatabase(self.tmp / "mdd.db")
        try:
            db.add_mdx(mdx_path)
            extracted = db.extract_mdx_resource("sound://pretend__us_1.mp3", "OALD Test")
            self.assertIsNotNone(extracted)
            assert extracted is not None
            self.assertEqual(extracted[0], fake_mp3)
            self.assertEqual(extracted[1], ".mp3")
        finally:
            db.close()

    def test_cross_block_mdx_and_mdd_reads_never_truncate(self) -> None:
        from hiroba.mdx.reader import MDDReader

        long_middle_def = "<div>" + ("alpha-definition-segment-" * 12) + "END_MID</div>"
        long_last_def = "<div>" + ("omega-final-segment-" * 14) + "END_LAST</div>"
        mdx_path = build_mdx_v2(
            self.tmp / "multiblock.mdx",
            [
                ("alpha", long_middle_def),
                ("beta", "<div>short</div>"),
                ("omega", long_last_def),
            ],
            record_block_size=40,
        )

        reader = MDXReader(mdx_path)
        try:
            self.assertGreater(len(reader._rec_blocks), 5)
            mid_hits = reader.lookup_exact("alpha")
            self.assertEqual(len(mid_hits), 1)
            self.assertIn("END_MID", " ".join(mid_hits[0]["glossary_text"]))
            self.assertEqual(" ".join(mid_hits[0]["glossary_text"]).count("alpha-definition-segment-"), 12)

            # Last record has rec_end == -1 and also spans multiple record blocks
            last_hits = reader.lookup_exact("omega")
            self.assertEqual(len(last_hits), 1)
            self.assertIn("END_LAST", " ".join(last_hits[0]["glossary_text"]))
            self.assertEqual(" ".join(last_hits[0]["glossary_text"]).count("omega-final-segment-"), 14)
        finally:
            reader.close()

        # Multi-block MDD binary resource (e.g. MP3 audio spanning several blocks)
        big_audio = bytes(range(256)) * 3 + b"TAIL_MARKER"
        small_blob = b"SMALL"
        header_xml = (
            '<Library_Data GeneratedByEngineVersion="2.0" RequiredEngineVersion="2.0" '
            'Encrypted="0" Encoding="" Format="" KeyCaseSensitive="No"/>\x00'
        )
        header_bytes = header_xml.encode("utf-16-le")
        header_adler = struct.pack("<I", zlib.adler32(header_bytes) & 0xFFFFFFFF)
        sorted_items = [("\\audio.mp3", big_audio), ("\\z_last.bin", big_audio[::-1])]
        rec_raw = bytearray()
        key_entries: list[tuple[int, str]] = []
        for k, blob in sorted_items:
            key_entries.append((len(rec_raw), k))
            rec_raw.extend(blob)
        rec_raw_bytes = bytes(rec_raw)
        raw_chunks = [rec_raw_bytes[i : i + 64] for i in range(0, len(rec_raw_bytes), 64)]
        rec_packed = bytearray()
        rec_info = bytearray()
        for ch in raw_chunks:
            p = _pack_mdx_block(ch, comp_type=2)
            rec_packed.extend(p)
            rec_info.extend(struct.pack(">QQ", len(p), len(ch)))

        kb_raw = bytearray()
        for off, k in key_entries:
            kb_raw.extend(struct.pack(">Q", off))
            kb_raw.extend(k.encode("utf-16-le") + b"\x00\x00")
        kb_packed = _pack_mdx_block(bytes(kb_raw), comp_type=2)
        fk, lk = key_entries[0][1], key_entries[-1][1]
        kbi_raw = (
            struct.pack(">Q", len(key_entries))
            + struct.pack(">H", len(fk)) + fk.encode("utf-16-le") + b"\x00\x00"
            + struct.pack(">H", len(lk)) + lk.encode("utf-16-le") + b"\x00\x00"
            + struct.pack(">QQ", len(kb_packed), len(kb_raw))
        )
        kbi_packed = _pack_mdx_block(kbi_raw, comp_type=2)
        key_hdr = struct.pack(">QQQQQ", 1, len(key_entries), len(kbi_raw), len(kbi_packed), len(kb_packed))
        key_hdr_adler = struct.pack(">I", zlib.adler32(key_hdr) & 0xFFFFFFFF)
        rec_hdr = struct.pack(">QQQQ", len(raw_chunks), len(key_entries), len(rec_info), len(rec_packed))
        mdd_path = self.tmp / "multiblock.mdd"
        with mdd_path.open("wb") as f:
            for seg in (
                struct.pack(">I", len(header_bytes)),
                header_bytes,
                header_adler,
                key_hdr,
                key_hdr_adler,
                kbi_packed,
                kb_packed,
                rec_hdr,
                rec_info,
                rec_packed,
            ):
                f.write(seg)

        mdd_reader = MDDReader(mdd_path)
        try:
            self.assertGreater(len(mdd_reader._rec_blocks), 10)
            self.assertEqual(mdd_reader.lookup_resource("sound://audio.mp3"), big_audio)
            self.assertEqual(mdd_reader.lookup_resource("sound://z_last.bin"), big_audio[::-1])
        finally:
            mdd_reader.close()

    def test_closed_mdx_reader_refuses_to_reopen_fd(self) -> None:
        mdx_path = build_mdx_v2(
            self.tmp / "close_guard.mdx",
            [("中国", "<div>ちゅうごく【中国】 China</div>")],
        )
        reader = MDXReader(mdx_path)
        self.assertEqual(len(reader.lookup_exact("中国")), 1)
        self.assertIsNotNone(reader._fh)

        reader.close()
        self.assertTrue(reader.is_closed)
        self.assertIsNone(reader._fh)

        # Direct _ensure_fh() raises MDXError and never reopens FD
        with self.assertRaises(MDXError):
            reader._ensure_fh()
        self.assertIsNone(reader._fh)

        # Public lookup methods return empty cleanly without reopening FD
        self.assertEqual(reader.lookup_exact("中国"), [])
        self.assertEqual(reader.lookup_by_kana("ちゅうごく"), [])
        self.assertEqual(reader.sample_headwords(10), [])
        self.assertIsNone(reader._fh)

    def test_on_demand_katakana_prolonged_mark_lookup_and_ambiguous_mdx_lang(self) -> None:
        entries = sorted(
            [
                ("コーヒー", "<div>コーヒー coffee</div>"),
                ("ラーメン", "<div>ラーメン ramen</div>"),
                ("学校", "<div>がっこう【学校】 school</div>"),
                ("先生", "<div>せんせい【先生】 teacher</div>"),
                ("学生", "<div>がくせい【学生】 student</div>"),
                ("中国", "<div>ちゅうごく【中国】 China</div>"),
            ],
            key=lambda kv: kv[0].lower(),
        )
        # Ambiguous title & filename ("custom_dict.mdx") -> add_mdx uses sample_headwords to classify as 'ja'
        mdx_path = build_mdx_v2(
            self.tmp / "custom_dict.mdx",
            entries,
            title="Custom Lexicon",
            description="User dictionary",
        )
        reader = MDXReader(mdx_path)
        try:
            # Force on-demand key-block bisect mode (as used for >20k entry dictionaries)
            reader._on_demand_keys = True
            hits_from_hira = reader.lookup_by_kana("こーひー")
            self.assertEqual(len(hits_from_hira), 1)
            self.assertEqual(hits_from_hira[0]["expression"], "コーヒー")

            hits_from_kata = reader.lookup_by_kana("ラーメン")
            self.assertEqual(len(hits_from_kata), 1)
            self.assertEqual(hits_from_kata[0]["expression"], "ラーメン")
        finally:
            reader.close()

        db = DictionaryDatabase(self.tmp / "ambig_mdx.db")
        try:
            info = db.add_mdx(mdx_path)
            self.assertEqual(info.language, "ja")
            # Deleting dictionary evicts and closes the cached reader in MdxDictionarySource
            cached_reader = db.mdx_source._mdx_readers.get(info.id)
            self.assertIsNotNone(cached_reader)
            db.delete_dictionary(info.id)
            self.assertNotIn(info.id, db.mdx_source._mdx_readers)
            assert cached_reader is not None
            self.assertTrue(cached_reader.is_closed)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
