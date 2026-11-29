"""End-to-end integration tests wiring Yomitan, Bridge, Browser Extension, and GTK4 UI."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib

from lapis_miner.anki import AnkiConnectClient
from lapis_miner.bridge import BridgeServer
from lapis_miner.config import AppConfig
from lapis_miner.models import CapturePayload, CardType
from lapis_miner.ui.main_window import MainWindow
from lapis_miner.ui.services import UIServices
from lapis_miner.yomitan import DictionaryDatabase, YomitanLookupEngine


def _build_compound_yomitan_zip(dest: Path) -> Path:
    """Create a Yomitan v3 dictionary with 中国 and 人 (no combined 中国人 entry)."""
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr(
            "index.json",
            json.dumps(
                {
                    "title": "Integration Test Dict",
                    "format": 3,
                    "revision": "1.0",
                    "sequenced": True,
                }
            ),
        )
        zf.writestr(
            "term_bank_1.json",
            json.dumps(
                [
                    ["中国", "ちゅうごく", "n", "", 100, ["China", "中国"], 1, ""],
                    ["人", "ひと", "n", "", 90, ["person", "human"], 2, ""],
                    ["人", "じん", "n-suf", "", 80, ["-ian", "person of (nationality suffix)"], 3, ""],
                    ["食べる", "たべる", "v1", "v1", 100, ["to eat"], 4, ""],
                ],
                ensure_ascii=False,
            ),
        )
        zf.writestr(
            "term_meta_bank_1.json",
            json.dumps(
                [
                    ["中国", "pitch", {"reading": "ちゅうごく", "pitches": [{"position": 1}]}],
                    ["中国", "freq", {"reading": "ちゅうごく", "frequency": {"value": 320, "displayValue": "320"}}],
                ],
                ensure_ascii=False,
            ),
        )
    return dest


class TestEndToEndIntegration(unittest.TestCase):
    """Full 4-layer integration test without mocking Yomitan or BridgeServer."""

    @classmethod
    def setUpClass(cls) -> None:
        Adw.init()

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.db = DictionaryDatabase(self.tmp / "dict.db")
        zip_path = _build_compound_yomitan_zip(self.tmp / "dict.zip")
        self.db.import_zip(zip_path)
        self.engine = YomitanLookupEngine(self.db)

        self.captured: list[CapturePayload] = []
        self.bridge = BridgeServer(
            host="127.0.0.1",
            port=0,
            lookup_fn=self.engine.lookup,
            lookup_prefix_fn=self.engine.lookup_sentence_prefix,
            on_capture=self.captured.append,
        )
        self.bridge.start()

    def tearDown(self) -> None:
        self.bridge.stop()
        self.db.close()
        self._tmpdir.cleanup()

    def _post_json(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.bridge.port}{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_hover_prefix_compound_to_gtk_lapis_draft(self) -> None:
        """Hovering over '中国人です。' returns 中国人 -> ちゅうごくじん, captures to MainWindow, builds valid 22-field Lapis note."""
        # 1. Browser extension hover-scan sends snippet with mode="prefix"
        hover_res = self._post_json(
            "/api/lookup",
            {"text": "中国人です。東京で働いています。", "offset": 0, "mode": "prefix"},
        )
        self.assertEqual(hover_res["query"], "中国人")
        self.assertTrue(hover_res["is_compound_fallback"])
        self.assertEqual(hover_res["suggested_reading"], "ちゅうごくじん")
        self.assertEqual([c["text"] for c in hover_res["components"]], ["中国", "人"])

        # 2. Browser extension sends capture payload to /api/capture
        cap_resp = self._post_json(
            "/api/capture",
            {
                "expression": hover_res["query"],
                "reading": hover_res["suggested_reading"],
                "sentence": "私は中国人です。",
                "url": "https://example.jp/article",
                "title": "テスト記事",
                "is_sentence": False,
            },
        )
        self.assertTrue(cap_resp["ok"])
        self.assertEqual(len(self.captured), 1)

        # 3. Real GTK4 MainWindow consumes CapturePayload with real YomitanLookupEngine
        cfg = AppConfig(default_deck="japanese", default_model="Lapis")

        def sync_runner(fn, on_success=None, on_error=None):
            try:
                res = fn()
            except Exception as exc:  # noqa: BLE001
                if on_error:
                    on_error(exc)
            else:
                if on_success:
                    on_success(res)

        services = UIServices(
            config=cfg,
            db=self.db,
            lookup_engine=self.engine,
            run_async=sync_runner,
        )
        win = MainWindow(services=services)
        try:
            win.apply_capture_payload(self.captured[0], auto_lookup=True)
            # Drain any idle callbacks
            ctx = GLib.MainContext.default()
            while ctx.pending():
                ctx.iteration(False)

            self.assertEqual(win.expression_entry.get_text(), "中国人")
            self.assertEqual(win.reading_entry.get_text(), "ちゅうごくじん")
            self.assertEqual(win.furigana_entry.get_text(), "中国人[ちゅうごくじん]")

            # Switch to Word + Sentence card and build Lapis draft
            win.set_card_type(CardType.WORD_AND_SENTENCE)
            win.main_def_view.get_buffer().set_text("中国人，中国籍人士")
            draft = win.build_note_draft()
            fields = draft.to_anki_fields()

            expected_lapis_fields = [
                "Expression",
                "ExpressionFurigana",
                "ExpressionReading",
                "ExpressionAudio",
                "SelectionText",
                "MainDefinition",
                "DefinitionPicture",
                "Sentence",
                "SentenceFurigana",
                "SentenceAudio",
                "Picture",
                "Glossary",
                "Hint",
                "IsWordAndSentenceCard",
                "IsClickCard",
                "IsSentenceCard",
                "IsAudioCard",
                "PitchPosition",
                "PitchCategories",
                "Frequency",
                "FreqSort",
                "MiscInfo",
            ]
            self.assertEqual(list(fields.keys()), expected_lapis_fields)
            self.assertEqual(fields["Expression"], "中国人")
            self.assertEqual(fields["ExpressionReading"], "ちゅうごくじん")
            self.assertEqual(fields["ExpressionFurigana"], "中国人[ちゅうごくじん]")
            self.assertEqual(fields["IsWordAndSentenceCard"], "x")
            self.assertEqual(fields["IsSentenceCard"], "")
            self.assertEqual(fields["MainDefinition"], "中国人，中国籍人士")
            self.assertIn("私は中国人です。", fields["Sentence"])
            self.assertIn("テスト記事", fields["MiscInfo"])
        finally:
            win.destroy()

    def test_deinflection_via_bridge_lookup(self) -> None:
        """Exact lookup of inflected verb '食べました' resolves to 食べる via real Yomitan engine."""
        res = self._post_json("/api/lookup", {"text": "食べました", "offset": 0, "mode": "exact"})
        self.assertGreaterEqual(len(res["exact_entries"]), 1)
        self.assertEqual(res["exact_entries"][0]["expression"], "食べる")
        self.assertEqual(res["exact_entries"][0]["reading"], "たべる")

    def test_readonly_live_ankiconnect_lapis_schema_alignment(self) -> None:
        """If AnkiConnect is running locally with Lapis, verify our 22 fields match 100% (read-only)."""
        client = AnkiConnectClient()
        if not client.is_connected():
            self.skipTest("AnkiConnect not running locally")
        models = client.model_names()
        if "Lapis" not in models:
            self.skipTest("Lapis model not installed in local Anki")
        live_fields = client.model_field_names("Lapis")
        from lapis_miner.models import LapisNoteDraft

        draft_fields = list(LapisNoteDraft().to_anki_fields().keys())
        self.assertEqual(set(live_fields), set(draft_fields))


if __name__ == "__main__":
    unittest.main()
