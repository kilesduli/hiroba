"""Unit tests for hiroba.yomitan package."""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from hiroba.models import FrequencyEntry, PitchAccentEntry, TermEntry
from hiroba.yomitan import (
    DictionaryDatabase,
    YomitanLookupEngine,
    build_furigana,
    deinflect,
    format_frequency_fields,
    format_glossary_html,
    format_pitch_fields,
    furigana_to_reading,
    has_kanji,
    hiragana_to_katakana,
    is_kana,
    katakana_to_hiragana,
    render_glossary,
    render_structured_content_html,
    render_structured_content_text,
)
from hiroba.yomitan.furigana import (
    distribute_furigana,
    get_downstep_position,
    get_kana_mora_count,
    get_kana_morae,
    get_pitch_category,
    split_kana_moras,
)


def _create_synthetic_zip(
    dst_zip: Path,
    index: dict,
    terms: list,
    meta: list | None = None,
    tags: list | None = None,
) -> Path:
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("index.json", json.dumps(index, ensure_ascii=False))
        zf.writestr("term_bank_1.json", json.dumps(terms, ensure_ascii=False))
        if meta is not None:
            zf.writestr("term_meta_bank_1.json", json.dumps(meta, ensure_ascii=False))
        if tags is not None:
            zf.writestr("tag_bank_1.json", json.dumps(tags, ensure_ascii=False))
    return dst_zip


class TestFuriganaAndLapisFormatters(unittest.TestCase):
    def test_kana_helpers(self) -> None:
        self.assertEqual(katakana_to_hiragana("カタカナ"), "かたかな")
        self.assertEqual(katakana_to_hiragana("テキスト"), "てきすと")
        self.assertEqual(katakana_to_hiragana("ラーメン", keep_prolonged=True), "らーめん")
        self.assertEqual(katakana_to_hiragana("ラーメン", keep_prolonged=False), "らあめん")
        self.assertEqual(hiragana_to_katakana("ひらがな"), "ヒラガナ")
        self.assertTrue(is_kana("ちゅうごくじん"))
        self.assertTrue(is_kana("カタカナ"))
        self.assertFalse(is_kana("中国人"))
        self.assertFalse(is_kana(""))
        self.assertTrue(has_kanji("中国人"))
        self.assertTrue(has_kanji("食べる"))
        self.assertFalse(has_kanji("おいしい"))

    def test_kana_prolonged_expansion_and_small_ka_ke(self) -> None:
        # All 5 vowel rows (a/i/u/e/o) plus yoon combinations with keep_prolonged=False
        cases = [
            ("カー", "かあ"),
            ("キー", "きい"),
            ("クー", "くう"),
            ("ケー", "けえ"),
            ("コー", "こう"),
            ("キャー", "きゃあ"),
            ("キュート", "きゅうと"),
            ("コーヒー", "こうひい"),
            ("ショー", "しょう"),
            ("ラーメン", "らあめん"),
        ]
        for src, expected in cases:
            self.assertEqual(
                katakana_to_hiragana(src, keep_prolonged=False),
                expected,
                f"Failed prolonged expansion for {src!r}",
            )
        # Leading prolonged sound mark has no preceding kana to expand from
        self.assertEqual(katakana_to_hiragana("ー", keep_prolonged=False), "ー")
        # Small katakana ヵ / ヶ remain preserved as-is
        self.assertEqual(katakana_to_hiragana("一ヶ月"), "一ヶ月")
        self.assertEqual(katakana_to_hiragana("三ヵ月"), "三ヵ月")
        self.assertEqual(katakana_to_hiragana("ヵヶ", keep_prolonged=False), "ヵヶ")

    def test_kana_mora_utilities(self) -> None:
        # Small yoon/vowel kana merge into preceding mora; っ/ッ, ん/ン, ー are separate morae
        self.assertEqual(get_kana_morae("ちゅうごくじん"), ["ちゅ", "う", "ご", "く", "じ", "ん"])
        self.assertEqual(get_kana_mora_count("ちゅうごくじん"), 6)
        self.assertEqual(get_kana_morae("きょう"), ["きょ", "う"])
        self.assertEqual(get_kana_mora_count("きょう"), 2)
        self.assertEqual(get_kana_morae("がっこう"), ["が", "っ", "こ", "う"])
        self.assertEqual(get_kana_mora_count("がっこう"), 4)
        self.assertEqual(get_kana_morae("コーヒー"), ["コ", "ー", "ヒ", "ー"])
        self.assertEqual(get_kana_mora_count("コーヒー"), 4)
        self.assertEqual(get_kana_morae("キャット"), ["キャ", "ッ", "ト"])
        self.assertEqual(get_kana_mora_count("キャット"), 3)
        self.assertEqual(get_kana_morae("しんぶん"), ["し", "ん", "ぶ", "ん"])
        self.assertEqual(get_kana_mora_count("しんぶん"), 4)
        self.assertEqual(get_kana_morae(""), [])
        self.assertEqual(get_kana_mora_count(""), 0)

        # split_kana_moras filters non-kana characters before grouping morae
        self.assertEqual(split_kana_moras("ちゅうごくじん"), ["ちゅ", "う", "ご", "く", "じ", "ん"])
        self.assertEqual(split_kana_moras("今日(きょう)"), ["きょ", "う"])
        self.assertEqual(split_kana_moras("がっこう (test)!"), ["が", "っ", "こ", "う"])
        self.assertEqual(split_kana_moras("キャット-1"), ["キャ", "ッ", "ト"])
        self.assertEqual(split_kana_moras(""), [])

    def test_build_and_parse_furigana(self) -> None:
        self.assertEqual(build_furigana("中国人", "ちゅうごくじん"), "中国人[ちゅうごくじん]")
        self.assertEqual(build_furigana("食べる", "たべる"), "食[た]べる")
        self.assertEqual(build_furigana("おいしい", "おいしい"), "おいしい")
        self.assertEqual(build_furigana("打ち込む", "うちこむ"), "打[う]ち 込[こ]む")
        self.assertEqual(build_furigana("お手前", "おてまえ"), "お 手前[てまえ]")
        self.assertEqual(build_furigana("繰り返す", "くりかえす"), "繰[く]り 返[かえ]す")
        self.assertEqual(build_furigana("テキスト", "てきすと"), "テキスト")

        self.assertEqual(furigana_to_reading("中国人[ちゅうごくじん]"), "ちゅうごくじん")
        self.assertEqual(furigana_to_reading("中国[ちゅうごく] 人[じん]"), "ちゅうごくじん")
        self.assertEqual(furigana_to_reading("食[た]べる"), "たべる")
        self.assertEqual(furigana_to_reading("打[う]ち 込[こ]む"), "うちこむ")
        self.assertEqual(furigana_to_reading("お 手前[てまえ]"), "おてまえ")
        self.assertEqual(furigana_to_reading("繰[く]り 返[かえ]す"), "くりかえす")
        self.assertEqual(furigana_to_reading("おいしい"), "おいしい")

    def test_distribute_furigana_segments_and_ambiguous_fallback(self) -> None:
        # Unambiguous multi-segment words
        self.assertEqual(
            distribute_furigana("打ち込む", "うちこむ"),
            [("打", "う"), ("ち", ""), ("込", "こ"), ("む", "")],
        )
        self.assertEqual(
            distribute_furigana("お手前", "おてまえ"),
            [("お", ""), ("手前", "てまえ")],
        )
        self.assertEqual(
            distribute_furigana("食べる", "たべる"),
            [("食", "た"), ("べる", "")],
        )
        self.assertEqual(
            distribute_furigana("繰り返す", "くりかえす"),
            [("繰", "く"), ("り", ""), ("返", "かえ"), ("す", "")],
        )

        # Whole-word & ambiguous fallback cases
        self.assertEqual(distribute_furigana("今日", "きょう"), [("今日", "きょう")])
        self.assertEqual(build_furigana("今日", "きょう"), "今日[きょう]")
        # Repeated-kana anchor ambiguity (も|の|のけ vs もの|の|け) falls back to whole word
        self.assertEqual(distribute_furigana("物の怪", "もののけ"), [("物の怪", "もののけ")])
        self.assertEqual(build_furigana("物の怪", "もののけ"), "物の怪[もののけ]")

        # Edge cases: empty / equal / kana-only normalized match
        self.assertEqual(distribute_furigana("", "あ"), [])
        self.assertEqual(distribute_furigana("食べる", ""), [("食べる", "")])
        self.assertEqual(distribute_furigana("おいしい", "おいしい"), [("おいしい", "")])
        self.assertEqual(distribute_furigana("ラーメン", "らあめん"), [("ラーメン", "")])

    def test_downstep_position_and_pitch_category(self) -> None:
        # Integer passthrough
        self.assertEqual(get_downstep_position(0), 0)
        self.assertEqual(get_downstep_position(1), 1)
        self.assertEqual(get_downstep_position(4), 4)
        # H/L string patterns
        self.assertEqual(get_downstep_position("HLL"), 1)
        self.assertEqual(get_downstep_position("LHL"), 2)
        self.assertEqual(get_downstep_position("LHHL"), 3)
        self.assertEqual(get_downstep_position("LHHH"), 0)
        self.assertEqual(get_downstep_position("L"), 0)
        self.assertEqual(get_downstep_position("HHH"), -1)
        self.assertEqual(get_downstep_position(""), -1)

        # All five pitch accent categories
        self.assertEqual(get_pitch_category("さくら", 0), "heiban")
        self.assertEqual(get_pitch_category("いのち", 1), "atamadaka")
        self.assertEqual(get_pitch_category("こころ", 2), "nakadaka")
        self.assertEqual(get_pitch_category("おとこ", 3), "odaka")
        # Mora count accounts for merged small yoon (きょう = 2 morae -> pos 2 is odaka)
        self.assertEqual(get_pitch_category("きょう", 2), "odaka")
        self.assertEqual(get_pitch_category("たべる", 2, is_verb_or_adj=True), "kifuku")
        self.assertEqual(get_pitch_category("たべる", 0, is_verb_or_adj=True), "heiban")
        self.assertEqual(get_pitch_category("はし", -1), "")

    def test_format_pitch_fields(self) -> None:
        pitches = [
            PitchAccentEntry(dictionary="Kanjium", reading="ちゅうごくじん", position=4),
        ]
        pos_html, cats = format_pitch_fields(pitches, "ちゅうごくじん")
        self.assertEqual(pos_html, "<span>[4]</span>")
        self.assertEqual(cats, "nakadaka")

        multi = [
            PitchAccentEntry(dictionary="Kanjium", reading="はし", position=0),
            PitchAccentEntry(dictionary="Kanjium", reading="はし", position=1),
            PitchAccentEntry(dictionary="Kanjium", reading="はし", position=2),
        ]
        pos_html_m, cats_m = format_pitch_fields(multi, "はし")
        self.assertEqual(
            pos_html_m,
            "<ol><li><span>[0]</span></li><li><span>[1]</span></li><li><span>[2]</span></li></ol>",
        )
        self.assertEqual(cats_m, "heiban,atamadaka,odaka")

        # Verb kifuku classification
        verb_pitch = [
            PitchAccentEntry(dictionary="Kanjium", reading="たべる", position=2, tags=["v1"]),
        ]
        _, cats_v = format_pitch_fields(verb_pitch, "たべる")
        self.assertEqual(cats_v, "kifuku")

    def test_format_frequency_fields(self) -> None:
        freqs = [
            FrequencyEntry(dictionary="JPDB", display_value="100", value=100),
            FrequencyEntry(dictionary="BCCWJ", display_value="300", value=300),
        ]
        freq_html, freq_sort = format_frequency_fields(freqs)
        self.assertIn('<ul style="text-align: left;">', freq_html)
        self.assertIn("<li>JPDB: 100</li>", freq_html)
        self.assertIn("<li>BCCWJ: 300</li>", freq_html)
        # Harmonic mean of 100 and 300 is 150
        self.assertEqual(freq_sort, "150")

    def test_format_glossary_html(self) -> None:
        entries = [
            TermEntry(
                expression="中国",
                reading="ちゅうごく",
                dictionary="JMdict",
                glossary_text=["China"],
                glossary_html="China",
                definition_tags=["n"],
            )
        ]
        html_out = format_glossary_html(entries)
        self.assertTrue(
            html_out.startswith('<div style="text-align: left;" class="yomitan-glossary"><ol>')
        )
        self.assertIn('data-dictionary="JMdict"', html_out)
        self.assertIn("China", html_out)
        self.assertTrue(html_out.endswith("</ol></div>"))


class TestStructuredContent(unittest.TestCase):
    def test_structured_content_rendering_and_sanitization(self) -> None:
        glossary = [
            "plain text <unsafe>",
            {"type": "text", "text": "text object item"},
            {
                "type": "structured-content",
                "content": [
                    {
                        "tag": "span",
                        "data": {"content": "glossary", "subType": "main"},
                        "style": {"fontWeight": "bold", "marginTop": 1},
                        "content": [
                            {
                                "tag": "ruby",
                                "content": [
                                    "中国",
                                    {"tag": "rp", "content": "("},
                                    {"tag": "rt", "content": "ちゅうごく"},
                                    {"tag": "rp", "content": ")"},
                                ],
                            }
                        ],
                    },
                    {
                        "tag": "ul",
                        "content": [
                            {"tag": "li", "content": "item 1"},
                            {"tag": "li", "content": "item 2"},
                        ],
                    },
                    {
                        "tag": "table",
                        "content": [
                            {
                                "tag": "tr",
                                "content": [
                                    {"tag": "th", "content": "Col", "colSpan": 2},
                                ],
                            }
                        ],
                    },
                ],
            },
            {
                "type": "image",
                "path": "img.png",
                "description": "sample image desc",
            },
        ]
        plain, html_out = render_glossary(glossary)
        self.assertEqual(plain[0], "plain text <unsafe>")
        self.assertEqual(plain[1], "text object item")
        # Plain text strips rt/rp ruby annotations so text stays clean
        self.assertIn("中国", plain[2])
        self.assertNotIn("ちゅうごく", plain[2])
        self.assertIn("item 1", plain[2])
        self.assertEqual(plain[3], "sample image desc")

        # HTML preserves escaping, ruby, data-sc-*, styles, lists, tables
        self.assertIn("plain text &lt;unsafe&gt;", html_out)
        self.assertIn('data-sc-content="glossary"', html_out)
        self.assertIn('data-sc-sub-type="main"', html_out)
        self.assertIn("font-weight: bold", html_out)
        self.assertIn("margin-top: 1em", html_out)
        self.assertIn("<ruby>中国<rp>(</rp><rt>ちゅうごく</rt><rp>)</rp></ruby>", html_out)
        self.assertIn('colspan="2"', html_out)

    def test_sanitizes_dangerous_tags_urls_and_css(self) -> None:
        malicious = [
            {"tag": "script", "content": "alert(1)"},
            {"tag": "a", "href": "javascript:alert(1)", "content": "click"},
            {
                "tag": "div",
                "style": {"background": "url(javascript:alert(1))", "color": "red"},
                "content": "safe text",
            },
        ]
        html_out = render_structured_content_html(malicious)
        self.assertNotIn("<script", html_out)
        self.assertNotIn("javascript:", html_out)
        self.assertIn("color: red", html_out)
        self.assertIn("safe text", html_out)
        self.assertIn("safe text", render_structured_content_text(malicious))

    def test_style_property_mapping_and_filtering(self) -> None:
        node = {
            "tag": "div",
            "style": {
                "backgroundColor": "#fff",
                "borderRadius": "4px",
                "listStyleType": "disc",
                "textDecorationLine": ["underline", "overline"],
                "marginBottom": 0.5,
                "unsupportedProp": "ignored",
            },
            "content": "styled",
        }
        html_out = render_structured_content_html(node)
        self.assertIn("background-color: #fff", html_out)
        self.assertIn("border-radius: 4px", html_out)
        self.assertIn("list-style-type: disc", html_out)
        self.assertIn("text-decoration-line: underline overline", html_out)
        self.assertIn("margin-bottom: 0.5em", html_out)
        self.assertNotIn("unsupported", html_out)


class TestDeinflector(unittest.TestCase):
    def test_common_japanese_conjugations(self) -> None:
        cases = [
            ("食べました", "食べる", "v1"),
            ("食べませんでした", "食べる", "v1"),
            ("食べていました", "食べる", "v1"),
            ("食べなかった", "食べる", "v1"),
            ("食べられない", "食べる", "v1"),
            ("食べさせられた", "食べる", "v1"),
            ("食べたかった", "食べる", "v1"),
            ("読みました", "読む", "v5"),
            ("読んで", "読む", "v5"),
            ("読んだ", "読む", "v5"),
            ("読まない", "読む", "v5"),
            ("打ち込んでいた", "打ち込む", "v5"),
            ("行った", "行く", "v5"),
            ("行って", "行く", "v5"),
            ("勉強しました", "勉強する", "vs"),
            ("来ました", "来る", "vk"),
            ("来ない", "来る", "vk"),
            ("高かった", "高い", "adj-i"),
            ("高く", "高い", "adj-i"),
            ("高くなかった", "高い", "adj-i"),
            ("よかった", "いい", "adj-i"),
            ("いらっしゃいます", "いらっしゃる", "v5"),
            ("おっしゃいました", "おっしゃる", "v5"),
            ("くださいます", "くださる", "v5"),
            ("ございます", "ござる", "v5"),
            ("なさいます", "なさる", "v5"),
            ("仰います", "仰る", "v5"),
            ("下さいます", "下さる", "v5"),
        ]
        for surface, expected_base, expected_rule in cases:
            cands = deinflect(surface)
            matched = [
                c for c in cands if c.term == expected_base and expected_rule in c.rules
            ]
            self.assertTrue(
                matched,
                f"Expected {surface!r} to deinflect to {expected_base!r} ({expected_rule}), "
                f"got {[(c.term, set(c.rules)) for c in cands[:12]]}",
            )


class TestYomitanImportAndLookup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.db_path = self.tmp / "test_dicts.db"
        self.db = DictionaryDatabase(self.db_path)
        self.engine = YomitanLookupEngine(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self._tmpdir.cleanup()

    def _make_valid_dict_zip(self) -> Path:
        # Self-contained synthetic v3 dictionary fixture
        terms = [
            ["打ち込む", "うちこむ", "v5m", "v5", 10, ["to drive in", "to devote oneself"], 1, ""],
            ["打ち込む", "ぶちこむ", "v5m", "v5", 5, ["to throw into"], 2, ""],
            [
                "内容",
                "ないよう",
                "n",
                "",
                10,
                [
                    "naiyou definition 1",
                    {
                        "type": "structured-content",
                        "content": [
                            {"tag": "div", "data": {"a": "b"}, "content": "structured note"},
                            {"tag": "ruby", "content": ["内容", {"tag": "rt", "content": "ないよう"}]},
                            {"tag": "table", "content": [{"tag": "tr", "content": [{"tag": "td", "content": "cell"}]}]},
                        ],
                    },
                ],
                3,
                "",
            ],
            ["読む", "よむ", "v5m", "v5", 10, ["to read"], 4, ""],
            ["打つ", "うつ", "v5t", "v5", 10, ["to hit"], 5, ""],
            ["打", "だ", "n", "", 10, ["dozen"], 6, ""],
            ["食べる", "たべる", "v1", "v1", 10, ["to eat"], 7, ""],
            ["見る", "みる", "v1", "v1", 10, ["to see"], 8, ""],
            ["行く", "いく", "v5k-s", "v5", 10, ["to go"], 9, ""],
            ["来る", "くる", "vk", "vk", 10, ["to come"], 10, ""],
            ["する", "する", "vs-i", "vs", 10, ["to do"], 11, ""],
        ]
        meta = [
            ["打ち込む", "pitch", {"reading": "うちこむ", "pitches": [{"position": 0}, {"position": 3}]}],
            ["打ち込む", "freq", {"reading": "うちこむ", "frequency": 3}],
            *[[f"語{i}", "freq", {"frequency": i + 10}] for i in range(20)],
        ]
        return _create_synthetic_zip(
            self.tmp / "valid_dict.zip",
            index={"title": "Test Dictionary", "format": 3, "revision": "test"},
            terms=terms,
            meta=meta,
        )

    def test_import_v3_dictionary_and_lookup(self) -> None:
        zip_path = self._make_valid_dict_zip()
        progress_events: list[tuple[float, str]] = []

        info = self.db.import_zip(
            zip_path, progress_cb=lambda p, msg: progress_events.append((p, msg))
        )
        self.assertEqual(info.title, "Test Dictionary")
        self.assertEqual(info.revision, "test")
        self.assertEqual(info.format_version, 3)
        self.assertGreater(info.term_count, 10)
        self.assertGreater(info.meta_count, 20)
        self.assertTrue(progress_events)
        self.assertEqual(progress_events[-1][0], 1.0)

        # Exact term lookup with pitch + frequency metadata
        res = self.engine.lookup("打ち込む")
        self.assertFalse(res.is_compound_fallback)
        self.assertGreaterEqual(len(res.exact_entries), 2)
        self.assertEqual(res.exact_entries[0].expression, "打ち込む")
        self.assertEqual(res.suggested_reading, "うちこむ")
        self.assertEqual(res.suggested_furigana, "打[う]ち 込[こ]む")
        self.assertTrue(res.pitches)
        self.assertTrue(any(p.position == 0 for p in res.pitches))
        self.assertTrue(any(p.position == 3 for p in res.pitches))
        self.assertTrue(res.frequencies)
        self.assertTrue(any(f.value == 3 for f in res.frequencies))

        # Structured content term (内容)
        sc_res = self.engine.lookup("内容")
        self.assertEqual(len(sc_res.exact_entries), 1)
        entry = sc_res.exact_entries[0]
        self.assertIn("naiyou definition 1", entry.glossary_text)
        self.assertIn("<ruby>", entry.glossary_html)
        self.assertIn("<table", entry.glossary_html)
        self.assertIn('data-sc-a="b"', entry.glossary_html)

        # Deinflection against v3 dictionary entries (読む, 打つ)
        deinf_res = self.engine.lookup("読みました")
        self.assertFalse(deinf_res.is_compound_fallback)
        self.assertEqual(deinf_res.exact_entries[0].expression, "読む")
        self.assertEqual(deinf_res.suggested_reading, "よむ")
        self.assertTrue(deinf_res.exact_entries[0].deinflection_reasons)

        # Noun rule validation: 打った must match verb 打つ (v5), not noun 打 (n)
        utta_res = self.engine.lookup("打った")
        self.assertEqual(utta_res.exact_entries[0].expression, "打つ")

        # Enable / disable / delete lifecycle
        self.db.set_enabled(info.id, False)
        self.assertEqual(self.engine.lookup("読む").exact_entries, [])
        self.db.set_enabled(info.id, True)
        self.assertEqual(len(self.engine.lookup("読む").exact_entries), 1)
        self.db.delete_dictionary(info.id)
        self.assertEqual(self.db.list_dictionaries(), [])

    def test_v1_format_import_and_priority_ordering(self) -> None:
        v1_zip = _create_synthetic_zip(
            self.tmp / "v1_dict.zip",
            index={
                "title": "Legacy V1 Dict",
                "version": 1,
                "revision": "1.0",
                "tagMeta": {"n": {"category": "partOfSpeech", "order": 0, "notes": "noun", "score": 0}},
            },
            terms=[
                ["中国", "ちゅうごく", "n", "", 10, "China (v1)", "Middle Kingdom"],
            ],
        )
        v3_zip = _create_synthetic_zip(
            self.tmp / "v3_dict.zip",
            index={"title": "Modern V3 Dict", "format": 3, "revision": "3.0"},
            terms=[
                ["中国", "ちゅうごく", "n", "", 10, ["China (v3)"], 1, ""],
            ],
        )
        d1 = self.db.import_zip(v1_zip)
        d2 = self.db.import_zip(v3_zip)
        self.assertEqual(d1.format_version, 1)
        self.assertEqual(d2.format_version, 3)

        # Initially d1 (priority 0) precedes d2 (priority 1)
        res = self.engine.lookup("中国")
        self.assertEqual(res.exact_entries[0].dictionary, "Legacy V1 Dict")
        self.assertEqual(res.exact_entries[0].glossary_text, ["China (v1)", "Middle Kingdom"])

        # Swap priority so d2 comes first
        self.db.set_priority(d2.id, 0)
        self.db.set_priority(d1.id, 5)
        dicts = self.db.list_dictionaries()
        self.assertEqual([d.title for d in dicts], ["Modern V3 Dict", "Legacy V1 Dict"])

        res2 = self.engine.lookup("中国")
        self.assertEqual(res2.exact_entries[0].dictionary, "Modern V3 Dict")

    def test_compound_word_decomposition_chugokujin_and_sentence(self) -> None:
        comp_zip = _create_synthetic_zip(
            self.tmp / "compound_dict.zip",
            index={"title": "JMdict Subset", "format": 3, "revision": "test"},
            terms=[
                ["中国", "ちゅうごく", "n", "", 90, ["China"], 1, ""],
                ["人", "ひと", "n", "", 100, ["person", "human"], 2, ""],
                ["人", "じん", "n-suf", "", 40, ["(suffix) -ian; person of nationality"], 3, ""],
                ["人", "にん", "ctr", "", 30, ["counter for people"], 4, ""],
                ["三", "さん", "num", "", 80, ["three"], 5, ""],
                ["私", "わたし", "pn", "", 100, ["I", "me"], 6, ""],
                ["食べる", "たべる", "v1 vt", "v1", 100, ["to eat"], 7, ""],
                ["高い", "たかい", "adj-i", "adj-i", 100, ["high", "expensive"], 8, ""],
            ],
            meta=[
                ["中国", "pitch", {"reading": "ちゅうごく", "pitches": [{"position": 1}]}],
                ["食べる", "pitch", {"reading": "たべる", "pitches": [{"position": 2, "tags": ["v1"]}]}],
                ["食べる", "freq", {"reading": "たべる", "frequency": {"value": 250, "displayValue": "250"}}],
            ],
        )
        self.db.import_zip(comp_zip)

        # Crucial compound test: 中国人 (not in dict directly; dict has 中国 + 人 [ひと/じん/にん])
        res = self.engine.lookup("中国人")
        self.assertTrue(res.is_compound_fallback)
        self.assertEqual(res.exact_entries, [])
        self.assertEqual([c.text for c in res.components], ["中国", "人"])
        self.assertEqual(res.suggested_reading, "ちゅうごくじん")
        self.assertEqual(furigana_to_reading(res.suggested_furigana), "ちゅうごくじん")
        self.assertIn("[ちゅうごく]", res.suggested_furigana)
        self.assertIn("[じん]", res.suggested_furigana)
        # Verify bridge JSON serialization contract
        payload = res.to_dict()
        self.assertTrue(payload["is_compound_fallback"])
        self.assertEqual(payload["suggested_reading"], "ちゅうごくじん")
        self.assertEqual(len(payload["components"]), 2)

        # Counter reading after numeral: 三人 -> さんにん
        res_num = self.engine.lookup("三人")
        self.assertTrue(res_num.is_compound_fallback)
        self.assertEqual(res_num.suggested_reading, "さんにん")

        # Full sentence segmentation fallback
        sent_res = self.engine.lookup("私は中国人です")
        self.assertTrue(sent_res.is_compound_fallback)
        comp_texts = [c.text for c in sent_res.components]
        self.assertIn("私", comp_texts)
        self.assertIn("中国", comp_texts)
        self.assertIn("人", comp_texts)
        self.assertEqual(sent_res.suggested_reading, "わたしはちゅうごくじんです")
        self.assertEqual(
            furigana_to_reading(sent_res.suggested_furigana),
            "わたしはちゅうごくじんです",
        )

        # Deinflected exact lookup: 食べました -> 食べる
        eat_res = self.engine.lookup("食べました")
        self.assertFalse(eat_res.is_compound_fallback)
        self.assertEqual(eat_res.exact_entries[0].expression, "食べる")
        self.assertEqual(eat_res.suggested_reading, "たべる")
        self.assertEqual(eat_res.suggested_furigana, "食[た]べる")
        self.assertEqual(eat_res.pitches[0].position, 2)
        self.assertEqual(eat_res.frequencies[0].value, 250)

        # lookup_sentence_prefix for hover-scan
        hover_eat = self.engine.lookup_sentence_prefix("昨日食べました。", offset=2)
        self.assertFalse(hover_eat.is_compound_fallback)
        self.assertEqual(hover_eat.exact_entries[0].expression, "食べる")
        self.assertEqual(hover_eat.query, "食べました")

        hover_comp = self.engine.lookup_sentence_prefix("私は中国人です。", offset=2)
        self.assertTrue(hover_comp.is_compound_fallback)
        self.assertEqual(hover_comp.query, "中国人")
        self.assertEqual(hover_comp.suggested_reading, "ちゅうごくじん")
        self.assertEqual([c.text for c in hover_comp.components], ["中国", "人"])

        hover_plain = self.engine.lookup_sentence_prefix("中国に行く。", offset=0)
        self.assertFalse(hover_plain.is_compound_fallback)
        self.assertEqual(hover_plain.exact_entries[0].expression, "中国")

        # Out-of-bounds offset safety
        self.assertEqual(self.engine.lookup_sentence_prefix("中国", offset=99).query, "")

    def test_mecab_first_japanese_conjugation_and_idiom_hover(self) -> None:
        from hiroba.yomitan.tokenizer import MorphToken

        class FakeMeCabTokenizer:
            is_available = True
            backend_name = "mecab"

            def tokenize(self, text: str) -> list[MorphToken]:
                mapping = {
                    "食べさせられた": [
                        MorphToken("食べ", "食べる", "たべ", "動詞", "自立"),
                        MorphToken("させ", "させる", "させ", "動詞", "接尾"),
                        MorphToken("られ", "られる", "られ", "動詞", "接尾"),
                        MorphToken("た", "た", "た", "助動詞", ""),
                    ],
                    "食べていた": [
                        MorphToken("食べ", "食べる", "たべ", "動詞", "自立"),
                        MorphToken("て", "て", "て", "助詞", "接続助詞"),
                        MorphToken("い", "いる", "い", "動詞", "非自立"),
                        MorphToken("た", "た", "た", "助動詞", ""),
                    ],
                    "お兄さんが来た": [
                        MorphToken("お", "お", "お", "接頭詞", ""),
                        MorphToken("兄さん", "兄さん", "にいさん", "名詞", "一般"),
                        MorphToken("が", "が", "が", "助詞", "格助詞"),
                        MorphToken("来", "来る", "き", "動詞", "自立"),
                        MorphToken("た", "た", "た", "助動詞", ""),
                    ],
                }
                return mapping.get(text, [])

        ja_zip = _create_synthetic_zip(
            self.tmp / "mecab_first_ja.zip",
            index={"title": "明鏡日汉双解辞典", "format": 3, "revision": "1"},
            terms=[
                ["食べる", "たべる", "v1", "v1", 10, ["吃；进食"], 1, ""],
                ["お兄さん", "おにいさん", "n", "", 10, ["哥哥"], 2, ""],
                ["兄さん", "にいさん", "n", "", 5, ["兄长"], 3, ""],
            ],
        )
        self.db.import_zip(ja_zip)
        engine = YomitanLookupEngine(self.db, tokenizer=FakeMeCabTokenizer())

        # 1) Complex causative-passive conjugation resolved directly via MeCab -> 食べる
        res_caus_pass = engine.lookup("食べさせられた")
        self.assertFalse(res_caus_pass.is_compound_fallback)
        self.assertEqual(res_caus_pass.exact_entries[0].expression, "食べる")

        # 2) Progressive subsidiary verb chain resolved directly via MeCab -> 食べる
        res_prog = engine.lookup("食べていた")
        self.assertFalse(res_prog.is_compound_fallback)
        self.assertEqual(res_prog.exact_entries[0].expression, "食べる")

        # 3) Hover prefix on 食べさせられた resolves via MeCab predicate chain
        hover_pred = engine.lookup_sentence_prefix("昨日食べさせられた。", offset=2)
        self.assertFalse(hover_pred.is_compound_fallback)
        self.assertEqual(hover_pred.query, "食べさせられた")
        self.assertEqual(hover_pred.exact_entries[0].expression, "食べる")

        # 4) Hover prefix on お兄さんが来た preserves whole-word dictionary entry お兄さん (2-token merge)
        hover_idiom = engine.lookup_sentence_prefix("お兄さんが来た。", offset=0)
        self.assertFalse(hover_idiom.is_compound_fallback)
        self.assertEqual(hover_idiom.query, "お兄さん")
        self.assertEqual(hover_idiom.exact_entries[0].expression, "お兄さん")

    def test_annotate_sentence_furigana_preserves_whitespace_and_avoids_double_tokenize(self) -> None:
        from hiroba.yomitan.tokenizer import MorphToken

        class CountingTokenizer:
            backend_name = "mecab"
            is_available = True

            def __init__(self) -> None:
                self.calls: list[str] = []

            def tokenize(self, text: str) -> list[MorphToken]:
                self.calls.append(text)
                if "学生" in text:
                    # MeCab omits ASCII and fullwidth spaces from output tokens
                    return [
                        MorphToken("私", "私", "わたし", "名詞", "代名詞"),
                        MorphToken("は", "は", "は", "助詞", "係助詞"),
                        MorphToken("学生", "学生", "がくせい", "名詞", "一般"),
                        MorphToken("です", "です", "です", "助動詞", ""),
                    ]
                if text == "中国学校":
                    return [
                        MorphToken("中国", "中国", "ちゅうごく", "名詞", "固有名詞"),
                        MorphToken("学校", "学校", "がっこう", "名詞", "一般"),
                    ]
                return []

        tok = CountingTokenizer()
        engine = YomitanLookupEngine(self.db, tokenizer=tok)

        # ASCII spaces + <b>...</b> highlight
        annotated_ascii = engine.annotate_sentence_furigana("私 は <b>学生</b> です")
        self.assertEqual(annotated_ascii, "私[わたし] は <b>学生[がくせい]</b> です")

        # Fullwidth ideographic space \u3000 + <b>...</b> highlight
        annotated_fw = engine.annotate_sentence_furigana("私\u3000は<b>学生</b>です")
        self.assertEqual(annotated_fw, "私[わたし]\u3000は<b>学生[がくせい]</b>です")

        # Plain sentence without <b> also preserves whitespace
        annotated_plain = engine.annotate_sentence_furigana("私 は 学生 です")
        self.assertEqual(annotated_plain, "私[わたし] は 学生[がくせい] です")

        # Single lookup must not invoke tok.tokenize() twice when falling through to hybrid decomposition
        tok.calls.clear()
        res = engine.lookup("中国学校")
        self.assertTrue(res.is_compound_fallback)
        self.assertEqual(res.suggested_reading, "ちゅうごくがっこう")
        self.assertEqual(tok.calls, ["中国学校"])

    def test_set_priorities_single_transaction_and_single_mutation_bump(self) -> None:
        z1 = _create_synthetic_zip(
            self.tmp / "p1.zip",
            index={"title": "Dict One", "format": 3, "revision": "1"},
            terms=[["犬", "いぬ", "n", "", 10, ["dog 1"], 1, ""]],
        )
        z2 = _create_synthetic_zip(
            self.tmp / "p2.zip",
            index={"title": "Dict Two", "format": 3, "revision": "1"},
            terms=[["犬", "いぬ", "n", "", 10, ["dog 2"], 1, ""]],
        )
        z3 = _create_synthetic_zip(
            self.tmp / "p3.zip",
            index={"title": "Dict Three", "format": 3, "revision": "1"},
            terms=[["犬", "いぬ", "n", "", 10, ["dog 3"], 1, ""]],
        )
        d1 = self.db.import_zip(z1)
        d2 = self.db.import_zip(z2)
        d3 = self.db.import_zip(z3)

        ver_before = self.db.mutation_version
        self.db.set_priorities([d3.id, d1.id, d2.id])
        self.assertEqual(self.db.mutation_version, ver_before + 1)

        ordered = self.db.list_dictionaries()
        self.assertEqual([d.id for d in ordered], [d3.id, d1.id, d2.id])
        self.assertEqual([d.priority for d in ordered], [0, 1, 2])


if __name__ == "__main__":
    unittest.main()
