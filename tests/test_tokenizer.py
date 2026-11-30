"""Unit tests for independent Japanese morphological tokenizer and hybrid dictionary lookup."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from hiroba.yomitan import DictionaryDatabase, MorphTokenizer, YomitanLookupEngine
from hiroba.yomitan.tokenizer import parse_mecab_output


def _make_fake_mecab_runner(mapping: dict[str, str]):
    def _runner(cmd, input="", **_kwargs) -> subprocess.CompletedProcess[str]:
        text = input.strip()
        if text == "テスト":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="テスト\t名詞,サ変接続,*,*,*,*,テスト,テスト,テスト\nEOS\n", stderr=""
            )
        out = mapping.get(text, "EOS\n")
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    return _runner


class TestMorphologicalTokenizerAndHybridLookup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_mecab_ipadic_unidic_and_jumandic_formats(self) -> None:
        # 1) IPADIC (9 columns)
        ipadic = (
            "中国\t名詞,固有名詞,地域,国,*,*,中国,チュウゴク,チューゴク\n"
            "人\t名詞,接尾,一般,*,*,*,人,ジン,ジン\n"
            "EOS\n"
        )
        toks = parse_mecab_output(ipadic)
        self.assertEqual([(t.surface, t.base_form, t.reading) for t in toks], [
            ("中国", "中国", "ちゅうごく"),
            ("人", "人", "じん"),
        ])

        # 2) JUMANDIC (7 columns)
        juman = "大人\t名詞,普通名詞,*,*,大人,おとな,大人/おとな\nEOS\n"
        toks_j = parse_mecab_output(juman)
        self.assertEqual(toks_j[0].reading, "おとな")

        # 3) UniDic (17 columns)
        unidic = (
            "食べ\t動詞,一般,*,*,下一段-バ行,連用形-一般,タベル,食べる,食べ,タベ,食べる,タベル,和,*,*,*,*\n"
            "EOS\n"
        )
        toks_u = parse_mecab_output(unidic)
        self.assertEqual(toks_u[0].base_form, "食べる")
        self.assertEqual(toks_u[0].reading, "たべ")

    def test_hybrid_mecab_plus_sparse_dictionary_fills_missing_words(self) -> None:
        """Even when imported dict lacks '中国' and '私', MeCab supplies accurate readings
        while imported dict supplies definitions for matched morphemes."""
        zpath = self.tmp / "sparse_dict.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("index.json", json.dumps({"title": "Sparse Dict", "format": 3, "revision": "1"}))
            zf.writestr(
                "term_bank_1.json",
                json.dumps(
                    [
                        ["人", "じん", "n-suf", "", 80, ["-ian", "国籍后缀"], 1, ""],
                        ["食べ物", "たべもの", "n", "", 100, ["food", "食物"], 2, ""],
                    ],
                    ensure_ascii=False,
                ),
            )

        fake_outputs = {
            "中国人": (
                "中国\t名詞,固有名詞,地域,国,*,*,中国,チュウゴク,チューゴク\n"
                "人\t名詞,接尾,一般,*,*,*,人,ジン,ジン\n"
                "EOS\n"
            ),
            "私は中国人です。": (
                "私\t名詞,代名詞,一般,*,*,*,私,ワタシ,ワタシ\n"
                "は\t助詞,係助詞,*,*,*,*,は,ハ,ワ\n"
                "中国\t名詞,固有名詞,地域,国,*,*,中国,チュウゴク,チューゴク\n"
                "人\t名詞,接尾,一般,*,*,*,人,ジン,ジン\n"
                "です\t助動詞,*,*,*,特殊・デス,基本形,です,デス,デス\n"
                "。\t記号,句点,*,*,*,*,。,。,。\n"
                "EOS\n"
            ),
            "おいしい食べ物": (
                "おいしい\t形容詞,自立,*,*,形容詞・イ段,基本形,おいしい,オイシイ,オイシイ\n"
                "食べ\t動詞,自立,*,*,一段,連用形,食べる,タベ,タベ\n"
                "物\t名詞,接尾,一般,*,*,*,物,モノ,モノ\n"
                "EOS\n"
            ),
        }

        tok = MorphTokenizer(
            mecab_runner=_make_fake_mecab_runner(fake_outputs),
            which_fn=lambda name: "/usr/bin/mecab" if name == "mecab" else None,
            backend_override="mecab",
        )
        self.assertTrue(tok.is_available)
        self.assertEqual(tok.backend_name, "mecab")

        db = DictionaryDatabase(self.tmp / "hybrid.db")
        try:
            db.import_zip(zpath)
            engine = YomitanLookupEngine(db, tokenizer=tok, use_morphological=True)

            # 1) Compound word where '中国' is NOT in dictionary at all!
            res = engine.lookup("中国人")
            self.assertTrue(res.is_compound_fallback)
            self.assertEqual([c.text for c in res.components], ["中国", "人"])
            self.assertEqual(res.suggested_reading, "ちゅうごくじん")
            self.assertEqual(res.suggested_furigana, "中国[ちゅうごく] 人[じん]")
            # Imported dictionary definition still attached to '人'
            self.assertIn("国籍后缀", res.components[1].summary)

            # 2) Full sentence furigana annotation even with sparse dictionary
            sent_furi = engine.annotate_sentence_furigana("私は中国人です。")
            self.assertEqual(sent_furi, "私[わたし]は 中国[ちゅうごく] 人[じん]です。")

            # 3) Dictionary-guided merge: MeCab splits 食べ + 物, imported dict reunites 食べ物!
            res_merge = engine.lookup("おいしい食べ物")
            self.assertIn("食べ物", [c.text for c in res_merge.components])
            food_comp = [c for c in res_merge.components if c.text == "食べ物"][0]
            self.assertEqual(food_comp.reading, "たべもの")
            self.assertIn("food", food_comp.summary)
        finally:
            db.close()

    def test_graceful_fallback_when_mecab_unavailable(self) -> None:
        tok = MorphTokenizer(which_fn=lambda _: None, backend_override="mecab")
        self.assertFalse(tok.is_available)
        self.assertEqual(tok.backend_name, "none")
        self.assertIn("mecab-ipadic", tok.detail)

    def test_sentence_detection_token_chips_and_bold_furigana(self) -> None:
        zpath = self.tmp / "sent_dict.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("index.json", json.dumps({"title": "Test Dict", "format": 3, "revision": "1"}))
            zf.writestr(
                "term_bank_1.json",
                json.dumps(
                    [
                        ["十中八九", "じっちゅうはっく", "n", "", 90, ["十有八九"], 1, ""],
                    ],
                    ensure_ascii=False,
                ),
            )
        fake_outputs = {
            "中国人": "中国人\t名詞,一般,*,*,*,*,中国人,チュウゴクジン,チュウゴクジン\nEOS\n",
            "食べている": (
                "食べ\t動詞,自立,*,*,一段,連用形,食べる,タベ,タベ\n"
                "て\t助詞,接続助詞,*,*,*,*,て,テ,テ\n"
                "いる\t動詞,非自立,*,*,一段,基本形,いる,イル,イル\nEOS\n"
            ),
            "来なかった": (
                "来\t動詞,自立,*,*,カ変・来ル,未然形,来る,コ,コ\n"
                "なかっ\t助動詞,*,*,*,特殊・ナイ,連用タ接続,ない,ナカッ,ナカッ\n"
                "た\t助動詞,*,*,*,特殊・タ,基本形,た,タ,タ\nEOS\n"
            ),
            "彼は十中八九来ないと思う。": (
                "彼\t名詞,代名詞,一般,*,*,*,彼,カレ,カレ\n"
                "は\t助詞,係助詞,*,*,*,*,は,ハ,ワ\n"
                "十中八九\t名詞,副詞可能,*,*,*,*,十中八九,ジュッチュウハック,ジュッチューハック\n"
                "来\t動詞,自立,*,*,カ変・来ル,未然形,来る,コ,コ\n"
                "ない\t助動詞,*,*,*,特殊・ナイ,基本形,ない,ナイ,ナイ\n"
                "と\t助詞,格助詞,引用,*,*,*,と,ト,ト\n"
                "思う\t動詞,自立,*,*,五段・ワ行促音便,基本形,思う,オモウ,オモウ\n"
                "。\t記号,句点,*,*,*,*,。,。,。\nEOS\n"
            ),
            "彼は": "彼\t名詞,代名詞,一般,*,*,*,彼,カレ,カレ\nは\t助詞,係助詞,*,*,*,*,は,ハ,ワ\nEOS\n",
            "十中八九": "十中八九\t名詞,副詞可能,*,*,*,*,十中八九,ジュッチュウハック,ジュッチューハック\nEOS\n",
            "来ないと思う。": (
                "来\t動詞,自立,*,*,カ変・来ル,未然形,来る,コ,コ\n"
                "ない\t助動詞,*,*,*,特殊・ナイ,基本形,ない,ナイ,ナイ\n"
                "と\t助詞,格助詞,引用,*,*,*,と,ト,ト\n"
                "思う\t動詞,自立,*,*,五段・ワ行促音便,基本形,思う,オモウ,オモウ\n"
                "。\t記号,句点,*,*,*,*,。,。,。\nEOS\n"
            ),
            "私は中国人です": (
                "私\t名詞,代名詞,一般,*,*,*,私,ワタシ,ワタシ\n"
                "は\t助詞,係助詞,*,*,*,*,は,ハ,ワ\n"
                "中国人\t名詞,一般,*,*,*,*,中国人,チュウゴクジン,チュウゴクジン\n"
                "です\t助動詞,*,*,*,特殊・デス,基本形,です,デス,デス\nEOS\n"
            ),
        }
        tok = MorphTokenizer(
            mecab_runner=_make_fake_mecab_runner(fake_outputs),
            which_fn=lambda name: "/usr/bin/mecab" if name == "mecab" else None,
            backend_override="mecab",
        )
        db = DictionaryDatabase(self.tmp / "sent.db")
        try:
            db.import_zip(zpath)
            engine = YomitanLookupEngine(db, tokenizer=tok, use_morphological=True)

            # Words vs sentences
            self.assertFalse(engine.is_sentence("中国人"))
            self.assertFalse(engine.is_sentence("食べている"))
            self.assertFalse(engine.is_sentence("来なかった"))
            self.assertTrue(engine.is_sentence("彼は十中八九来ないと思う。"))
            self.assertTrue(engine.is_sentence("私は中国人です"))

            # Token chips merge verb + inflectional auxiliary (来 + ない -> 来ない, lemma=来る)
            tokens = engine.analyze_sentence_tokens("彼は十中八九来ないと思う。")
            surfaces = [t.surface for t in tokens]
            self.assertEqual(surfaces, ["彼", "は", "十中八九", "来ない", "と", "思う", "。"])
            konai = tokens[3]
            self.assertEqual(konai.base_form, "来る")
            self.assertTrue(konai.is_content_word)
            self.assertEqual("彼は十中八九来ないと思う。"[konai.start : konai.end], "来ない")
            self.assertFalse(tokens[1].is_content_word)  # は
            self.assertTrue(tokens[-1].is_punctuation)  # 。

            # Bold-preserving sentence furigana
            bold_furi = engine.annotate_sentence_furigana("彼は<b>十中八九</b>来ないと思う。")
            self.assertIn("<b>十中八九[じゅっちゅうはっく]</b>", bold_furi)
            self.assertIn("彼[かれ]は", bold_furi)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
