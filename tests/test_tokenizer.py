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


if __name__ == "__main__":
    unittest.main()
