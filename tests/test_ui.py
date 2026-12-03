"""Unit tests for Hiroba GTK4 + Libadwaita UI."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from hiroba.app import HirobaApplication
from hiroba.config import AppConfig
from hiroba.models import (
    CapturePayload,
    CardType,
    CompoundComponent,
    DictionaryInfo,
    FrequencyEntry,
    LLMAnalysisResult,
    LapisNoteDraft,
    LookupResult,
    OCRResult,
    PitchAccentEntry,
    TermEntry,
)
from hiroba.ui.main_window import MainWindow, _get_text, _set_text
from hiroba.ui.services import UIServices
from hiroba.ui.settings_window import SettingsWindow


def _sync_run_async(fn, on_success=None, on_error=None):
    """Synchronous runner for deterministic unit tests."""
    try:
        res = fn()
    except Exception as exc:  # noqa: BLE001
        if on_error is not None:
            on_error(exc)
    else:
        if on_success is not None:
            on_success(res)


def _flush_gtk_events(max_iters: int = 30) -> None:
    ctx = GLib.MainContext.default()
    for _ in range(max_iters):
        if not ctx.pending():
            break
        ctx.iteration(False)


class MockAnkiClient:
    def __init__(self, duplicates: list[int] | None = None) -> None:
        self.duplicates = duplicates or []
        self.added_notes: list[tuple[LapisNoteDraft, bool]] = []
        self.deleted_notes: list[list[int]] = []
        self.decks = ["japanese", "japanese::mining", "Default"]

    def version(self) -> int:
        return 6

    def is_connected(self) -> bool:
        return True

    def deck_names(self) -> list[str]:
        return list(self.decks)

    def find_duplicates(
        self, expression: str, deck_name: str | None = None, model_name: str = "Lapis"
    ) -> list[int]:
        return list(self.duplicates)

    def add_lapis_note(self, draft: LapisNoteDraft, allow_duplicate: bool = False) -> int:
        self.added_notes.append((draft, allow_duplicate))
        return 1700000000 + len(self.added_notes)

    def delete_notes(self, note_ids: list[int]) -> None:
        self.deleted_notes.append([int(nid) for nid in note_ids])


class MockLookupEngine:
    def __init__(self, results: dict[str, LookupResult] | None = None) -> None:
        self.results = results or {}

    def lookup(self, text: str, max_results: int = 20) -> LookupResult:
        return self.results.get(text, LookupResult(query=text))


class MockLLMClient:
    def __init__(self, analysis: LLMAnalysisResult | None = None) -> None:
        self.analysis = analysis
        self.calls: list[dict[str, Any]] = []

    def analyze_expression(
        self,
        expression: str,
        sentence: str = "",
        reading_hint: str = "",
        is_sentence: bool = False,
    ) -> LLMAnalysisResult:
        self.calls.append(
            {
                "expression": expression,
                "sentence": sentence,
                "reading_hint": reading_hint,
                "is_sentence": is_sentence,
            }
        )
        return self.analysis or LLMAnalysisResult(
            expression=expression,
            reading="ちゅうごくじん",
            furigana="中国人[ちゅうごくじん]",
            main_definition="中国人，中国籍人士",
            sentence_translation="我是中国人。",
            sentence_furigana="私[わたし]は中国人[ちゅうごくじん]です。",
            pitch_hint="起伏 [4]",
            notes="由「中国」与后缀「人（じん）」构成",
        )

    def test_connection(self) -> tuple[bool, str]:
        return True, "Connected (gpt-4o-mini)"


class MockRecordingSession:
    def __init__(self, out_path: Path) -> None:
        self._out_path = out_path
        self.stopped = False

    def stop(self) -> Path:
        self.stopped = True
        self._out_path.write_bytes(b"RIFF....WAVE")
        return self._out_path


class MockAudioService:
    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir
        self.played: list[str] = []
        self.requested_sources: list[str] = []
        self.auto_resolved_source: str = "google_tts"

    def fetch_audio(
        self,
        expression: str,
        reading: str = "",
        output_dir: Path | None = None,
        source: str | None = None,
    ) -> Path:
        path, _src = self.fetch_audio_with_source(expression, reading=reading, output_dir=output_dir, source=source)
        return path

    def fetch_audio_with_source(
        self,
        expression: str,
        reading: str = "",
        output_dir: Path | None = None,
        source: str | None = None,
    ) -> tuple[Path, str]:
        req = source or "auto"
        self.requested_sources.append(req)
        actual = self.auto_resolved_source if req == "auto" else req
        out = self.tmp_dir / f"{expression}_{actual}.mp3"
        out.write_bytes(b"ID3fake")
        return out, actual

    def play_audio(self, path: Path | str) -> None:
        self.played.append(str(path))

    def start_recording(self, output_path: Path | None = None) -> MockRecordingSession:
        return MockRecordingSession(output_path or (self.tmp_dir / "recorded.wav"))


class MockDictDB:
    def __init__(self) -> None:
        self.dicts = [
            DictionaryInfo(
                id=1,
                title="JMdict (English)",
                revision="2025.01",
                format_version=3,
                enabled=True,
                priority=0,
                term_count=180500,
                meta_count=0,
            ),
            DictionaryInfo(
                id=2,
                title="Kanjium Pitch",
                revision="2024.11",
                format_version=3,
                enabled=True,
                priority=1,
                term_count=0,
                meta_count=124000,
            ),
        ]

    def list_dictionaries(self) -> list[DictionaryInfo]:
        return sorted(self.dicts, key=lambda d: d.priority)

    def set_enabled(self, dict_id: int, enabled: bool) -> None:
        for d in self.dicts:
            if d.id == dict_id:
                d.enabled = enabled

    def set_priority(self, dict_id: int, priority: int) -> None:
        for d in self.dicts:
            if d.id == dict_id:
                d.priority = priority

    def delete_dictionary(self, dict_id: int) -> None:
        self.dicts = [d for d in self.dicts if d.id != dict_id]


def _make_compound_lookup_result() -> LookupResult:
    return LookupResult(
        query="中国人",
        exact_entries=[],
        components=[
            CompoundComponent(
                text="中国",
                reading="ちゅうごく",
                furigana="中国[ちゅうごく]",
                summary="China; 中国",
                entries=[
                    TermEntry(
                        expression="中国",
                        reading="ちゅうごく",
                        dictionary="JMdict",
                        glossary_text=["China", "中国"],
                    )
                ],
            ),
            CompoundComponent(
                text="人",
                reading="じん",
                furigana="人[じん]",
                summary="person; -ian (nationality suffix)",
                entries=[
                    TermEntry(
                        expression="人",
                        reading="じん",
                        dictionary="JMdict",
                        glossary_text=["-ian", "person (suffix)"],
                    )
                ],
            ),
        ],
        suggested_reading="ちゅうごくじん",
        suggested_furigana="中国人[ちゅうごくじん]",
        pitches=[PitchAccentEntry(dictionary="Kanjium", reading="ちゅうごくじん", position=4)],
        frequencies=[FrequencyEntry(dictionary="JPDB", display_value="#1842", value=1842)],
        is_compound_fallback=True,
    )


class TestHirobaUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        Adw.init()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.anki = MockAnkiClient()
        self.lookup_engine = MockLookupEngine({"中国人": _make_compound_lookup_result()})
        self.llm = MockLLMClient()
        self.audio = MockAudioService(self.tmp_path)
        self.db = MockDictDB()
        self.config = AppConfig(default_deck="japanese", default_model="Lapis")
        self.services = UIServices(
            config=self.config,
            db=self.db,
            lookup_engine=self.lookup_engine,
            anki=self.anki,
            llm=self.llm,
            audio=self.audio,
            audio_detect_fn=lambda _cfg: {
                "jpod101": {"id": "jpod101", "available": True, "detail": "接口可用"},
                "voicevox": {"id": "voicevox", "available": False, "detail": "未运行"},
                "google_tts": {"id": "google_tts", "available": True, "detail": "接口可用"},
            },
            run_async=_sync_run_async,
        )
        self.window = MainWindow(services=self.services, auto_refresh_anki=True)

    def tearDown(self) -> None:
        self.window.destroy()
        _flush_gtk_events()
        self._tmp.cleanup()

    def test_window_creation_and_compact_dimensions(self) -> None:
        self.assertEqual(self.window.get_title(), "Hiroba")
        w, h = self.window.get_default_size()
        self.assertEqual((w, h), (460, 640))
        req_w, req_h = self.window.get_size_request()
        self.assertEqual((req_w, req_h), (380, 500))
        # Connected status & decks populated from MockAnkiClient
        self.assertTrue(self.window._anki_connected)
        self.assertEqual(self.window.get_selected_deck(), "japanese")

    def test_auto_furigana_and_manual_override(self) -> None:
        self.window.expression_entry.set_text("中国人")
        self.window.reading_entry.set_text("ちゅうごくじん")
        self.assertEqual(self.window.furigana_entry.get_text(), "中国人[ちゅうごくじん]")

        self.window.expression_entry.set_text("食べる")
        self.window.reading_entry.set_text("たべる")
        self.assertEqual(self.window.furigana_entry.get_text(), "食[た]べる")

        self.window.expression_entry.set_text("おいしい")
        self.window.reading_entry.set_text("おいしい")
        self.assertEqual(self.window.furigana_entry.get_text(), "おいしい")

        # Manual override persists across reading edits until reset
        self.window.expression_entry.set_text("中国人")
        self.window.reading_entry.set_text("ちゅうごくじん")
        self.window.furigana_entry.set_text("中国[ちゅうごく] 人[じん]")
        self.assertTrue(self.window._furigana_manual)
        self.window.reading_entry.set_text("ちゅうごくひと")
        self.assertEqual(self.window.furigana_entry.get_text(), "中国[ちゅうごく] 人[じん]")

        self.window.reset_auto_furigana()
        self.assertFalse(self.window._furigana_manual)
        self.assertEqual(self.window.furigana_entry.get_text(), "中国人[ちゅうごくひと]")

    def test_draft_mapping_and_card_types(self) -> None:
        self.window.expression_entry.set_text("中国人")
        self.window.reading_entry.set_text("ちゅうごくじん")
        _set_text(self.window.main_def_view, "中国人，中国籍人士")
        _set_text(self.window.sentence_view, "私は中国人です。")
        self.window.sentence_furigana_entry.set_text("私[わたし]は中国人[ちゅうごくじん]です。")
        self.window.hint_entry.set_text("国籍表达")
        self.window.misc_info_entry.set_text("NHK News")
        self.window.tags_entry.set_text("hiroba jlpt-n5")

        img_file = self.tmp_path / "shot.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.window.set_picture_attachment(img_file)
        self.window.picture_attach_check.set_active(True)

        self.window.set_card_type(CardType.WORD_AND_SENTENCE)
        draft = self.window.build_note_draft()
        fields = draft.to_anki_fields()

        self.assertEqual(draft.deck_name, "japanese")
        self.assertEqual(draft.model_name, "Lapis")
        self.assertEqual(fields["Expression"], "中国人")
        self.assertEqual(fields["ExpressionReading"], "ちゅうごくじん")
        self.assertEqual(fields["ExpressionFurigana"], "中国人[ちゅうごくじん]")
        self.assertEqual(fields["MainDefinition"], "中国人，中国籍人士")
        self.assertEqual(fields["Sentence"], "私は中国人です。")
        self.assertEqual(fields["SentenceFurigana"], "私[わたし]は中国人[ちゅうごくじん]です。")
        self.assertEqual(fields["Hint"], "国籍表达")
        self.assertEqual(fields["MiscInfo"], "NHK News")
        self.assertEqual(fields["IsWordAndSentenceCard"], "x")
        self.assertEqual(fields["IsSentenceCard"], "")
        self.assertEqual(fields["IsClickCard"], "")
        self.assertEqual(fields["IsAudioCard"], "")
        self.assertEqual(draft.tags, ["hiroba", "jlpt-n5"])
        self.assertEqual(draft.picture_path, str(img_file))

        # Unchecking picture attachment omits picture_path from draft
        self.window.picture_attach_check.set_active(False)
        self.assertIsNone(self.window.build_note_draft().picture_path)

        # Verify all other Lapis card types toggle the right field
        for ct, field_key in [
            (CardType.VOCAB, None),
            (CardType.SENTENCE, "IsSentenceCard"),
            (CardType.CLICK, "IsClickCard"),
            (CardType.AUDIO, "IsAudioCard"),
        ]:
            self.window.set_card_type(ct)
            f = self.window.build_note_draft().to_anki_fields()
            for key in ("IsWordAndSentenceCard", "IsSentenceCard", "IsClickCard", "IsAudioCard"):
                self.assertEqual(f[key], "x" if key == field_key else "")

    def test_compound_lookup_and_fill_in(self) -> None:
        self.window.expression_entry.set_text("中国人")
        self.window.trigger_lookup()

        # Lookup immediately auto-fills reading, furigana, and empty definition/glossary!
        self.assertTrue(self.window.lookup_revealer.get_reveal_child())
        self.assertTrue(self.window.compound_box.get_visible())
        self.assertTrue(self.window.pitch_badge.get_visible())
        self.assertTrue(self.window.freq_badge.get_visible())
        self.assertEqual(self.window.reading_entry.get_text(), "ちゅうごくじん")
        self.assertEqual(self.window.furigana_entry.get_text(), "中国人[ちゅうごくじん]")
        self.assertIn("中国", _get_text(self.window.main_def_view))
        self.assertIn("人", _get_text(self.window.main_def_view))
        self.assertIn("yomitan-glossary", _get_text(self.window.glossary_view))

        # Manual re-fill from drawer still works cleanly
        assert self.window._last_lookup is not None
        self.window._apply_compound_fill(self.window._last_lookup, include_reading=True)
        self.assertEqual(self.window.reading_entry.get_text(), "ちゅうごくじん")

        # Fill definition only preserves custom reading
        self.window.reading_entry.set_text("カスタム")
        self.window._apply_compound_fill(self.window._last_lookup, include_reading=False)
        self.assertEqual(self.window.reading_entry.get_text(), "カスタム")

    def test_llm_audio_ocr_duplicate_and_add_to_anki(self) -> None:
        self.anki.duplicates = [999]
        self.window.expression_entry.set_text("中国人")
        self.window.check_duplicate_async("中国人")
        self.assertTrue(self.window.dup_badge.get_visible())

        # LLM analysis populates reading, furigana, definition, sentence furigana, hint
        # AND auto-fetches audio silently (audio_auto_play_on_fetch defaults to False).
        # Auto cascade resolves to google_tts -> inline button shows "TTS" (no "自动" or "禁用").
        self.window.trigger_llm_analyze()
        self.assertEqual(self.window.reading_entry.get_text(), "ちゅうごくじん")
        self.assertIn("中国人，中国籍人士", _get_text(self.window.main_def_view))
        self.assertIn("例句翻译：我是中国人。", _get_text(self.window.main_def_view))
        self.assertIsNotNone(self.window._audio_path)
        self.assertEqual(self.window.audio_source_btn.get_label(), "TTS")
        self.assertEqual(len(self.audio.played), 0)

        # Manual click on fetch_audio_btn plays the already-fetched audio directly WITHOUT re-fetching!
        fetches_before = len(self.audio.requested_sources)
        self.window.trigger_fetch_audio(auto_triggered=False)
        self.assertEqual(len(self.audio.requested_sources), fetches_before)
        self.assertEqual(len(self.audio.played), 1)

        # Selecting the SAME source ("google_tts") again also plays directly WITHOUT re-fetching!
        self.window.set_audio_source("google_tts")
        self.assertEqual(len(self.audio.requested_sources), fetches_before)
        self.assertEqual(len(self.audio.played), 2)

        # Switching audio source to a DIFFERENT source ("jpod101") fetches from jpod101 and plays!
        self.window.set_audio_source("jpod101")
        self.assertEqual(self.config.audio_source, "auto")
        self.assertEqual(self.window._current_audio_source, "jpod101")
        self.assertEqual(self.window.audio_source_btn.get_label(), "JPod")
        self.assertEqual(len(self.audio.requested_sources), fetches_before + 1)
        self.assertEqual(self.audio.requested_sources[-1], "jpod101")
        self.assertEqual(len(self.audio.played), 3)

        # When audio_auto_play_on_fetch=True, auto-fetch on fill plays automatically too!
        self.config.audio_auto_play_on_fetch = True
        self.window.set_audio_attachment(None)
        self.window.trigger_llm_analyze()
        self.assertEqual(len(self.audio.played), 4)

        # Microphone recording toggle start/stop -> audio source button switches to "本地"
        self.window.record_audio_btn.set_active(True)
        self.assertIsNotNone(self.window._recording_session)
        self.assertEqual(self.window.audio_source_btn.get_label(), "本地")
        self.window.record_audio_btn.set_active(False)
        self.assertIsNone(self.window._recording_session)
        self.assertEqual(self.window.audio_source_btn.get_label(), "本地")
        self.assertTrue(str(self.window._audio_path).endswith("recorded.wav"))
        # Clicking fetch_audio_btn while in "本地" mode plays the local recording directly!
        self.window.trigger_fetch_audio(auto_triggered=False)
        self.assertEqual(len(self.audio.played), 5)

        # No allow_dup_check in advanced fields!
        self.assertFalse(hasattr(self.window, "allow_dup_check"))

        # Because dup_badge (⚠ 已存在) is visible for 中国人, trigger_add_to_anki prompts before adding
        self.window.trigger_add_to_anki()
        self.assertEqual(len(self.anki.added_notes), 0)
        self.assertIsNotNone(self.window._last_dup_dialog)
        dlg = self.window._last_dup_dialog
        dlg.emit("response", "force")
        dlg.force_close()
        self.assertEqual(len(self.anki.added_notes), 1)
        draft, allow_dup = self.anki.added_notes[0]
        self.assertEqual(draft.expression, "中国人")
        self.assertTrue(allow_dup)

        # Fresh non-duplicate word submits directly with allow_duplicate=False and no dialog
        self.anki.duplicates = []
        self.window.expression_entry.set_text("学生")
        self.window.check_duplicate_async("学生")
        self.assertFalse(self.window.dup_badge.get_visible())
        self.window.trigger_add_to_anki()
        self.assertIsNone(self.window._last_dup_dialog)
        self.assertEqual(len(self.anki.added_notes), 2)
        self.assertEqual(self.anki.added_notes[1][0].expression, "学生")
        self.assertFalse(self.anki.added_notes[1][1])

        # Duplicate error returned from AnkiConnect on submit -> prompts & allows force retry
        orig_add = self.anki.add_lapis_note

        def _fail_dup_once(d: LapisNoteDraft, allow_duplicate: bool = False) -> int:
            if not allow_duplicate:
                raise RuntimeError("cannot create note because it is a duplicate")
            return orig_add(d, allow_duplicate=True)

        self.anki.add_lapis_note = _fail_dup_once  # type: ignore[method-assign]
        try:
            self.window.expression_entry.set_text("日本")
            self.window.trigger_add_to_anki()
            self.assertEqual(len(self.anki.added_notes), 2)
            self.assertIsNotNone(self.window._last_dup_dialog)
            dlg2 = self.window._last_dup_dialog
            dlg2.emit("response", "force")
            dlg2.force_close()
            self.assertEqual(len(self.anki.added_notes), 3)
            self.assertEqual(self.anki.added_notes[2][0].expression, "日本")
            self.assertTrue(self.anki.added_notes[2][1])
        finally:
            self.anki.add_lapis_note = orig_add  # type: ignore[method-assign]
        # Settings audio source switches immediately sync to MainWindow dropdown & label!
        sw = self.window.open_settings()
        try:
            sw._toggle_audio_source("jpod101", False)
            sw._toggle_audio_source("voicevox", False)
            self.assertEqual(self.config.audio_enabled_sources, ["google_tts"])
            self.assertEqual(list(self.window._audio_source_checks.keys()), ["google_tts"])
            self.assertEqual(self.window.audio_source_btn.get_label(), "TTS")
        finally:
            sw.destroy()

        # Form cleared after successful add
        self.assertEqual(self.window.expression_entry.get_text(), "")

    def test_capture_payload_and_ocr_result(self) -> None:
        payload = CapturePayload(
            expression="中国人",
            sentence="私は中国人です。",
            reading="",
            definition="",
            url="https://example.jp/article",
            title="日本語記事",
            is_sentence=False,
        )
        self.window.apply_capture_payload(payload, auto_lookup=True)
        self.assertEqual(self.window.expression_entry.get_text(), "中国人")
        self.assertEqual(self.window.reading_entry.get_text(), "ちゅうごくじん")
        self.assertEqual(_get_text(self.window.sentence_view), "私は中国人です。")
        self.assertIn("日本語記事", self.window.misc_info_entry.get_text())

        # Sentence capture switches card type
        sent_payload = CapturePayload(
            expression="東京で働いています。",
            sentence="東京で働いています。",
            is_sentence=True,
        )
        self.window.apply_capture_payload(sent_payload, auto_lookup=False)
        self.assertEqual(self.window.get_card_type(), CardType.SENTENCE)

        # OCR result with screenshot
        img_file = self.tmp_path / "ocr.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.window.clear_fields()
        self.window.apply_ocr_result(
            OCRResult(text="中国人", image_path=str(img_file), backend="vision_llm")
        )
        self.assertEqual(self.window.expression_entry.get_text(), "中国人")
        self.assertTrue(self.window.picture_revealer.get_reveal_child())

    def test_app_bridge_quick_add(self) -> None:
        app = HirobaApplication(config=self.config, services=self.services)
        res = app._bridge_on_quick_add(
            CapturePayload(
                expression="中国人",
                sentence="私は中国人です。",
                title="Test Page",
                url="https://example.com",
            )
        )
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.anki.added_notes), 1)
        draft, _ = self.anki.added_notes[0]
        self.assertEqual(draft.expression_reading, "ちゅうごくじん")
        self.assertEqual(draft.expression_furigana, "中国人[ちゅうごくじん]")

    def test_settings_window_presets_dicts_and_persistence(self) -> None:
        saved_callbacks: list[AppConfig] = []
        settings = SettingsWindow(
            services=self.services,
            on_saved=lambda cfg: saved_callbacks.append(cfg),
        )
        try:
            # Verify LLM preset (DeepSeek = index 2) fills Base URL & Model
            settings.llm_preset_row.set_selected(2)
            self.assertEqual(settings.llm_base_url_row.get_text(), "https://api.deepseek.com/v1")
            self.assertEqual(settings.llm_model_row.get_text(), "deepseek-chat")

            # Edit Anki & Bridge settings
            settings.default_deck_row.set_text("japanese::immersive")
            settings.default_card_type_row.set_selected(1)  # word_and_sentence
            settings.default_tags_row.set_text("hiroba anime")
            settings.bridge_port_row.set_value(19876)

            # Dictionary reorder & disable & delete
            self.assertEqual(len(self.db.list_dictionaries()), 2)
            settings._move_dict(self.db.list_dictionaries(), 1, -1)
            self.assertEqual(self.db.list_dictionaries()[0].title, "Kanjium Pitch")
            settings._toggle_dict(1, False)
            self.assertFalse(next(d for d in self.db.dicts if d.id == 1).enabled)

            cfg_file = self.tmp_path / "config.json"
            settings.save_settings(path=cfg_file)
            self.assertEqual(len(saved_callbacks), 1)

            reloaded = AppConfig.load(cfg_file)
            self.assertEqual(reloaded.default_deck, "japanese::immersive")
            self.assertEqual(reloaded.default_card_type, "word_and_sentence")
            self.assertEqual(reloaded.default_tags, ["hiroba", "anime"])
            self.assertEqual(reloaded.llm_base_url, "https://api.deepseek.com/v1")
            self.assertEqual(reloaded.llm_model, "deepseek-chat")
            self.assertEqual(reloaded.bridge_port, 19876)
        finally:
            settings.destroy()
            _flush_gtk_events()

    def test_pitch_accent_from_llm_and_manual_entry(self) -> None:
        # 1) LLM pitch_hint ("5 (中高)") populates PitchPosition & PitchCategories for Lapis
        self.window.expression_entry.set_text("十中八九")
        self.window.apply_llm_result(
            LLMAnalysisResult(
                expression="十中八九",
                reading="じっちゅうはっく",
                furigana="十中八九[じっちゅうはっく]",
                main_definition="十有八九",
                pitch_hint="5 (中高)",
            )
        )
        self.assertEqual(self.window.pitch_entry.get_text(), "5")
        fields = self.window.build_note_draft().to_anki_fields()
        self.assertEqual(fields["PitchPosition"], "<span>[5]</span>")
        self.assertEqual(fields["PitchCategories"], "nakadaka")
        self.assertTrue(self.window.pitch_badge.get_visible())
        self.assertIn("[5]", self.window.pitch_badge.get_text())

        # 2) Manual pitch edit supports multiple numbers & circled digits
        self.window.pitch_entry.set_text("0, ⑤")
        fields2 = self.window.build_note_draft().to_anki_fields()
        self.assertEqual(
            fields2["PitchPosition"],
            "<ol><li><span>[0]</span></li><li><span>[5]</span></li></ol>",
        )
        self.assertEqual(fields2["PitchCategories"], "heiban,nakadaka")

        # 3) Clearing pitch_entry clears PitchPosition and hides badge
        self.window.pitch_entry.set_text("")
        fields3 = self.window.build_note_draft().to_anki_fields()
        self.assertEqual(fields3["PitchPosition"], "")
        self.assertEqual(fields3["PitchCategories"], "")
        self.assertFalse(self.window.pitch_badge.get_visible())

    def test_ergonomic_sentence_token_chips_selection_and_keep_sentence(self) -> None:
        from hiroba.models import SentenceToken

        # Attach rich fake sentence helpers onto fake lookup_engine
        def _fake_is_sentence(text: str) -> bool:
            return "。" in text or "は" in text

        def _fake_tokens(sentence: str) -> list[SentenceToken]:
            # "私は中国人です。"
            return [
                SentenceToken("私", "私", "わたし", "名詞", 0, 1, True, False),
                SentenceToken("は", "は", "は", "助詞", 1, 2, False, False),
                SentenceToken("中国人", "中国人", "ちゅうごくじん", "名詞", 2, 5, True, False),
                SentenceToken("です", "です", "です", "助動詞", 5, 7, False, False),
                SentenceToken("。", "。", "。", "記号", 7, 8, False, True),
            ]

        def _fake_annotate(sentence: str) -> str:
            return sentence.replace("私", "私[わたし]").replace("中国人", "中国人[ちゅうごくじん]")

        self.lookup_engine.is_sentence = _fake_is_sentence  # type: ignore[attr-defined]
        self.lookup_engine.analyze_sentence_tokens = _fake_tokens  # type: ignore[attr-defined]
        self.lookup_engine.annotate_sentence_furigana = _fake_annotate  # type: ignore[attr-defined]

        # 1) Pasting a full sentence into top box and clicking Lookup stages it with Token Chips
        self.window.clear_fields()
        self.window.expression_entry.set_text("私は中国人です。")
        self.window.trigger_lookup()
        self.assertEqual(self.window.expression_entry.get_text(), "")
        self.assertEqual(_get_text(self.window.sentence_view), "私は中国人です。")
        self.assertEqual(self.window.get_card_type(), CardType.SENTENCE)
        self.assertTrue(self.window.sentence_tokens_revealer.get_reveal_child())
        self.assertEqual(len(self.window._sentence_tokens), 5)

        # 2) Clicking token chip [中国人] (index 2) sets Expression, bolds ONLY 中国人,
        # syncs bold SentenceFurigana, switches to context card type, and runs lookup!
        self.window.select_sentence_token(2)
        self.assertEqual(self.window.expression_entry.get_text(), "中国人")
        self.assertEqual(_get_text(self.window.sentence_view), "私は<b>中国人</b>です。")
        self.assertEqual(
            self.window.sentence_furigana_entry.get_text(),
            "私[わたし]は<b>中国人[ちゅうごくじん]</b>です。",
        )
        self.assertEqual(self.window.get_card_type(), CardType.WORD_AND_SENTENCE)
        self.assertEqual(self.window.reading_entry.get_text(), "ちゅうごくじん")

        # 3) Clicking a different token [私] (index 0) cleanly moves <b> without leaving stale tags!
        self.window.set_card_type(CardType.CLICK)
        self.window.select_sentence_token(0)
        self.assertEqual(self.window.expression_entry.get_text(), "私")
        self.assertEqual(_get_text(self.window.sentence_view), "<b>私</b>は中国人です。")
        # Keeps user's chosen CLICK card type!
        self.assertEqual(self.window.get_card_type(), CardType.CLICK)

        # 4) Shift+Click (extend_selection=True) to index 2 selects phrase "私は中国人"
        self.window.select_sentence_token(2, extend_selection=True)
        self.assertEqual(self.window.expression_entry.get_text(), "私は中国人")
        self.assertEqual(_get_text(self.window.sentence_view), "<b>私は中国人</b>です。")

        # 5) Highlighting text inside sentence_view reveals "选中设为词条" and sets target cleanly
        buf = self.window.sentence_view.get_buffer()
        it1 = buf.get_iter_at_offset(5)  # inside "<b>私は中国人</b>です。" -> "中国人"
        it2 = buf.get_iter_at_offset(8)
        buf.select_range(it1, it2)
        self.assertTrue(self.window.selection_to_expr_btn.get_visible())
        self.window.apply_sentence_selection_as_expression()
        self.assertEqual(self.window.expression_entry.get_text(), "中国人")
        self.assertEqual(_get_text(self.window.sentence_view), "私は<b>中国人</b>です。")

        # 6) With 保留例句 active, adding to Anki clears only word fields & keeps sentence + chips!
        self.window.keep_sentence_btn.set_active(True)
        self.anki.duplicates = []
        self.window.check_duplicate_async("中国人")
        before_count = len(self.anki.added_notes)
        self.window.trigger_add_to_anki()
        self.assertEqual(len(self.anki.added_notes), before_count + 1)
        self.assertEqual(self.window.expression_entry.get_text(), "")
        self.assertEqual(_get_text(self.window.sentence_view), "私は中国人です。")
        self.assertTrue(self.window.sentence_tokens_revealer.get_reveal_child())

    def test_post_add_llm_pitch_enrichment_and_toggle(self) -> None:
        updated_calls: list[tuple[int, dict[str, str], str | None]] = []
        pitch_calls: list[tuple[str, str, str]] = []

        def fake_update(note_id: int, fields: dict[str, str], model_name: str | None = None) -> None:
            updated_calls.append((note_id, dict(fields), model_name))

        def fake_analyze_pitch(expression: str, reading: str = "", sentence: str = "") -> tuple[str, bool]:
            pitch_calls.append((expression, reading, sentence))
            return "0 (平板)", False

        self.anki.update_note_fields = fake_update  # type: ignore[attr-defined]
        self.llm.analyze_pitch = fake_analyze_pitch  # type: ignore[attr-defined]
        self.config.llm_api_key = "sk-test"
        self.config.llm_auto_pitch_after_add = True
        self.anki.duplicates = []

        # 1) Japanese word without pitch -> adds card, then LLM analyzes pitch & patches Anki note!
        self.window.clear_fields()
        self.window.set_card_type(CardType.WORD_AND_SENTENCE)
        self.window.expression_entry.set_text("学生")
        self.window.reading_entry.set_text("がくせい")
        _set_text(self.window.sentence_view, "私は<b>学生</b>です。")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(pitch_calls), 1)
        self.assertEqual(pitch_calls[0], ("学生", "がくせい", "私は学生です。"))
        self.assertEqual(len(updated_calls), 1)
        nid, patched, model_name = updated_calls[0]
        self.assertEqual(patched["PitchPosition"], "<span>[0]</span>")
        self.assertEqual(patched["PitchCategories"], "heiban")
        self.assertEqual(model_name, "Lapis")

        # 2) Already has pitch -> skips LLM call!
        self.window.clear_fields()
        self.window.set_card_type(CardType.VOCAB)
        self.window.expression_entry.set_text("学生")
        self.window.reading_entry.set_text("がくせい")
        self.window.pitch_entry.set_text("0")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(pitch_calls), 1)

        # 3) Full sentence card -> skips LLM pitch!
        self.window.clear_fields()
        self.window.set_card_type(CardType.SENTENCE)
        _set_text(self.window.sentence_view, "私は学生です。")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(pitch_calls), 1)

        # 4) English card -> skips Japanese pitch!
        self.window.clear_fields()
        self.window.set_card_type(CardType.VOCAB)
        self.window.expression_entry.set_text("ephemeral")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(pitch_calls), 1)

        # 5) Toggle OFF in SettingsWindow -> skips LLM pitch!
        sw = SettingsWindow(services=self.services, transient_for=self.window)
        try:
            self.assertTrue(sw.llm_auto_pitch_row.get_active())
            sw.llm_auto_pitch_row.set_active(False)
            sw.apply_to_config()
            self.assertFalse(self.config.llm_auto_pitch_after_add)
        finally:
            sw.destroy()

        self.window.clear_fields()
        self.window.set_card_type(CardType.VOCAB)
        self.window.expression_entry.set_text("学生")
        self.window.reading_entry.set_text("がくせい")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(pitch_calls), 1)

    def test_anki_status_auto_polling_tracks_start_and_stop(self) -> None:
        from hiroba.anki.client import AnkiConnectError

        class ToggleAnki:
            def __init__(self) -> None:
                self.online = False
                self.version_calls = 0
                self.deck_calls = 0
                self.last_timeout: float | None = None

            def version(self, *, timeout: float | None = None) -> int:
                self.version_calls += 1
                self.last_timeout = timeout
                if not self.online:
                    raise AnkiConnectError("Failed to connect to AnkiConnect")
                return 6

            def deck_names(self) -> list[str]:
                self.deck_calls += 1
                if not self.online:
                    raise AnkiConnectError("Failed to connect to AnkiConnect")
                return ["Default", "japanese", "english"]

            def find_duplicates(self, *_args, **_kwargs) -> list[int]:
                return []

        fake_anki = ToggleAnki()
        services = UIServices(
            config=AppConfig(default_deck="japanese"),
            anki=fake_anki,
            audio_detect_fn=lambda _c: {},
            run_async=lambda fn, ok=None, err=None: self._run_sync(fn, ok, err),
        )
        win = MainWindow(services=services, auto_refresh_anki=True)
        try:
            # 1) Initial startup while Anki is closed -> shows offline + poll timer registered
            self.assertFalse(win._anki_connected)
            self.assertEqual(win.anki_status_label.get_text(), "离线")
            self.assertIsNotNone(win._anki_poll_timeout_id)
            self.assertEqual(fake_anki.version_calls, 1)
            self.assertEqual(fake_anki.deck_calls, 0)

            # 2) While window is hidden (e.g. minimized to tray), poll tick skips probing
            win.set_visible(False)
            self.assertTrue(win._on_anki_poll_tick())
            self.assertEqual(fake_anki.version_calls, 1)

            # 3) Anki starts up; window becomes visible -> immediately detects online & loads decks!
            fake_anki.online = True
            win.set_visible(True)
            self.assertTrue(win._anki_connected)
            self.assertEqual(win.anki_status_label.get_text(), "Anki")
            self.assertEqual(fake_anki.deck_calls, 1)
            self.assertEqual(fake_anki.last_timeout, 2.0)

            # 4) Subsequent poll tick while already online checks version() only (no redundant deck_names())
            prev_ver = fake_anki.version_calls
            self.assertTrue(win._on_anki_poll_tick())
            self.assertEqual(fake_anki.version_calls, prev_ver + 1)
            self.assertEqual(fake_anki.deck_calls, 1)

            # 5) Anki closes -> next poll tick automatically flips indicator back to offline!
            fake_anki.online = False
            self.assertTrue(win._on_anki_poll_tick())
            self.assertFalse(win._anki_connected)
            self.assertEqual(win.anki_status_label.get_text(), "离线")

            # 6) Anki starts again -> next poll tick automatically reconnects & refreshes decks!
            fake_anki.online = True
            self.assertTrue(win._on_anki_poll_tick())
            self.assertTrue(win._anki_connected)
            self.assertEqual(win.anki_status_label.get_text(), "Anki")
            self.assertEqual(fake_anki.deck_calls, 2)
        finally:
            win.destroy()

        # 7) Destroying window cleans up the polling timer
        self.assertIsNone(win._anki_poll_timeout_id)

    def test_post_add_llm_whole_sentence_translation_and_toggle(self) -> None:
        from unittest.mock import patch

        from hiroba.llm.client import LLMClient

        # Part A: LLMClient.translate_sentence retries transient 503 and strips think/fences
        cfg = AppConfig(
            llm_base_url="https://api.deepseek.com",
            llm_api_key="sk-test",
            llm_model="deepseek-chat",
            llm_target_lang="简体中文",
        )
        client = LLMClient(cfg)
        sleeps: list[float] = []
        responses = [
            type("R", (), {"status_code": 503, "text": "Service Unavailable", "json": lambda self: {}})(),
            type(
                "R",
                (),
                {
                    "status_code": 200,
                    "text": "",
                    "json": lambda self: {
                        "choices": [{"message": {"content": "<think>hmm</think>「安妮喜欢假想的东西。」"}}]
                    },
                },
            )(),
        ]
        with patch("hiroba.llm.client.requests.post", side_effect=responses):
            tr = client.translate_sentence(
                "Annie loved pretend thing.",
                language="en",
                sleep_fn=sleeps.append,
            )
        self.assertEqual(tr, "安妮喜欢假想的东西。")
        self.assertEqual(sleeps, [1.0])

        # Part B: MainWindow post-add whole-sentence translation (JA Lapis + EN Hiroba English + skips + toggle)
        updated_calls: list[tuple[int, dict[str, str], str | None]] = []
        tr_calls: list[tuple[str, str | None]] = []

        def fake_update(note_id: int, fields: dict[str, str], model_name: str | None = None) -> None:
            updated_calls.append((note_id, dict(fields), model_name))

        def fake_translate(sentence: str, *, language: str | None = None, **_kw) -> str:
            tr_calls.append((sentence, language))
            return "翻译结果：" + sentence

        self.anki.update_note_fields = fake_update  # type: ignore[attr-defined]
        self.llm.translate_sentence = fake_translate  # type: ignore[attr-defined]
        self.config.llm_api_key = "sk-test"
        self.config.llm_auto_translate_sentence_after_add = True
        self.anki.duplicates = []

        # 1) Japanese whole-sentence card (no word selected) -> patches MainDefinition on Lapis
        self.window.clear_fields()
        self.window.set_card_type(CardType.SENTENCE)
        _set_text(self.window.sentence_view, "今日はとても良い天気ですね。")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(tr_calls), 1)
        self.assertEqual(tr_calls[0], ("今日はとても良い天気ですね。", "ja"))
        self.assertEqual(len(updated_calls), 1)
        self.assertEqual(updated_calls[0][1], {"MainDefinition": "翻译结果：今日はとても良い天気ですね。"})
        self.assertEqual(updated_calls[0][2], "Lapis")

        # 2) English whole-sentence card (no word selected) -> patches SentenceTranslation on Hiroba English
        self.window.clear_fields()
        self.window.set_language_mode("en")
        self.window.set_card_type(CardType.SENTENCE)
        _set_text(self.window.sentence_view, "Annie loved pretend thing.")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(tr_calls), 2)
        self.assertEqual(tr_calls[1], ("Annie loved pretend thing.", "en"))
        self.assertEqual(len(updated_calls), 2)
        self.assertEqual(
            updated_calls[1][1],
            {"SentenceTranslation": "翻译结果：Annie loved pretend thing."},
        )
        self.assertEqual(updated_calls[1][2], "Hiroba English")

        # 3) Sentence card WITH a word selected (<b>bold</b> or distinct Expression) -> SKIPS auto-translate!
        self.window.clear_fields()
        self.window.set_language_mode("en")
        self.window.set_card_type(CardType.SENTENCE)
        self.window.expression_entry.set_text("pretend")
        _set_text(self.window.sentence_view, "Annie loved <b>pretend</b> thing.")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(tr_calls), 2)

        # 4) Whole-sentence card that ALREADY has a translation -> SKIPS auto-translate!
        self.window.clear_fields()
        self.window.set_language_mode("ja")
        self.window.set_card_type(CardType.SENTENCE)
        _set_text(self.window.sentence_view, "明日は雨です。")
        _set_text(self.window.main_def_view, "明天会下雨。")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(tr_calls), 2)

        # 5) Toggle OFF in SettingsWindow -> persists & SKIPS auto-translate!
        sw = SettingsWindow(services=self.services, transient_for=self.window)
        try:
            self.assertTrue(sw.llm_auto_translate_sentence_row.get_active())
            sw.llm_auto_translate_sentence_row.set_active(False)
            sw.apply_to_config()
            self.assertFalse(self.config.llm_auto_translate_sentence_after_add)
        finally:
            sw.destroy()

        self.window.clear_fields()
        self.window.set_language_mode("ja")
        self.window.set_card_type(CardType.SENTENCE)
        _set_text(self.window.sentence_view, "明日は晴れです。")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(tr_calls), 2)

    def test_pos_aware_duplicate_allows_different_pos_without_prompt(self) -> None:
        self.window.set_language_mode("en")
        self.window.expression_entry.set_text("pretend")
        self.window.pos_entry.set_text("adjective")
        self.anki.duplicates = [777]
        self.anki.notes_info = lambda ids: [  # type: ignore[attr-defined]
            {"noteId": 777, "fields": {"Word": {"value": "pretend"}, "PartOfSpeech": {"value": "verb"}}}
        ]
        self.window.check_duplicate_async("pretend")
        self.assertTrue(self.window._duplicate_allow_auto)
        self.assertEqual(self.window._duplicate_note_ids, [])
        self.assertIn("异词性", self.window.dup_badge.get_text())

        # Submitting should NOT prompt and should pass allow_duplicate=True directly!
        before = len(self.anki.added_notes)
        self.window.trigger_add_to_anki()
        self.assertEqual(len(self.anki.added_notes), before + 1)
        _draft, allow_dup = self.anki.added_notes[-1]
        self.assertTrue(allow_dup)

    def test_settings_window_show_toast_does_not_raise(self) -> None:
        sw = SettingsWindow(services=self.services, transient_for=self.window)
        try:
            sw._show_toast("测试提示消息")
        finally:
            sw.destroy()

    def test_post_add_background_audio_reuses_inflight_fetch_and_patches_anki(self) -> None:
        import threading

        stored_files: list[Path] = []
        updated_calls: list[tuple[int, dict[str, str], str | None]] = []
        patch_done = threading.Event()
        audio_started = threading.Event()
        release_audio = threading.Event()

        def fake_store(path: Path | str, filename: str | None = None) -> str:
            p = Path(path)
            stored_files.append(p)
            return filename or p.name

        def fake_update(note_id: int, fields: dict[str, str], model_name: str | None = None) -> None:
            updated_calls.append((note_id, dict(fields), model_name))
            patch_done.set()

        orig_fetch = self.audio.fetch_audio_with_source
        fetch_count = 0

        def slow_fetch(
            expression: str,
            reading: str = "",
            output_dir: Path | None = None,
            source: str | None = None,
            lang: str = "ja",
        ) -> tuple[Path, str]:
            nonlocal fetch_count
            fetch_count += 1
            audio_started.set()
            self.assertTrue(release_audio.wait(timeout=5.0))
            return orig_fetch(expression, reading=reading, output_dir=output_dir, source=source)

        self.anki.store_media_file_from_path = fake_store  # type: ignore[attr-defined]
        self.anki.update_note_fields = fake_update  # type: ignore[attr-defined]
        self.anki.duplicates = []
        self.audio.fetch_audio_with_source = slow_fetch  # type: ignore[method-assign]
        self.config.audio_auto_play_on_fetch = True

        # Use a real threaded async runner for audio & post-add tasks while keeping add_note synchronous
        spawned: list[threading.Thread] = []

        def hybrid_run_async(fn, on_success=None, on_error=None):
            name = getattr(fn, "__qualname__", "")
            if "trigger_fetch_audio" in name or "_maybe_post_add_audio" in name:
                def _worker() -> None:
                    try:
                        res = fn()
                    except Exception as exc:  # noqa: BLE001
                        if on_error is not None:
                            GLib.idle_add(lambda e=exc: (on_error(e), False)[1])
                    else:
                        if on_success is not None:
                            GLib.idle_add(lambda r=res: (on_success(r), False)[1])

                t = threading.Thread(target=_worker, daemon=True)
                spawned.append(t)
                t.start()
                return
            self._run_sync(fn, on_success, on_error)

        self.services.run_async = hybrid_run_async

        # 1) Start auto-fetching audio for 学生, then immediately submit BEFORE audio finishes!
        self.window.clear_fields()
        self.window.set_card_type(CardType.VOCAB)
        self.window.expression_entry.set_text("学生")
        self.window.reading_entry.set_text("がくせい")
        self.window.trigger_fetch_audio(auto_triggered=True)
        self.assertTrue(audio_started.wait(timeout=3.0))
        self.assertIsNone(self.window._audio_path)

        # Click Add while audio is still loading
        self.window.trigger_add_to_anki()
        self.assertEqual(len(self.anki.added_notes), 1)
        added_draft, _ = self.anki.added_notes[0]
        self.assertIsNone(added_draft.expression_audio_path)
        self.assertEqual(self.window.expression_entry.get_text(), "")

        # Now let the in-flight audio request finish
        release_audio.set()
        self.assertTrue(patch_done.wait(timeout=5.0))
        for t in spawned:
            t.join(timeout=3.0)
        _flush_gtk_events()

        # Reused the in-flight fetch (only 1 fetch total!), patched Anki note, and did NOT pollute cleared form
        self.assertEqual(fetch_count, 1)
        self.assertEqual(len(stored_files), 1)
        self.assertEqual(len(updated_calls), 1)
        nid, patched, model_name = updated_calls[0]
        self.assertEqual(nid, 1700000001)
        self.assertEqual(model_name, "Lapis")
        self.assertEqual(patched, {"ExpressionAudio": f"[sound:{stored_files[0].name}]"})
        self.assertIsNone(self.window._audio_path)
        self.assertEqual(self.audio.played, [])

    def test_post_add_background_audio_fast_submit_english_and_skips(self) -> None:
        stored_files: list[Path] = []
        updated_calls: list[tuple[int, dict[str, str], str | None]] = []

        def fake_store(path: Path | str, filename: str | None = None) -> str:
            p = Path(path)
            stored_files.append(p)
            return filename or p.name

        def fake_update(note_id: int, fields: dict[str, str], model_name: str | None = None) -> None:
            updated_calls.append((note_id, dict(fields), model_name))

        self.anki.store_media_file_from_path = fake_store  # type: ignore[attr-defined]
        self.anki.update_note_fields = fake_update  # type: ignore[attr-defined]
        self.anki.duplicates = []

        # 1) English fast submit (no audio preloaded yet) -> backfills WordAudio for Hiroba English
        self.window.clear_fields()
        self.window.set_language_mode("en")
        self.window.set_card_type(CardType.VOCAB)
        self.window.expression_entry.set_text("ephemeral")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(updated_calls), 1)
        nid, patched, model_name = updated_calls[0]
        self.assertEqual(model_name, "Hiroba English")
        self.assertIn("WordAudio", patched)
        self.assertTrue(patched["WordAudio"].startswith("[sound:ephemeral_"))

        # 2) Already has audio attached -> skips post-add audio patch
        self.window.clear_fields()
        self.window.set_language_mode("ja")
        self.window.expression_entry.set_text("学生")
        self.window.reading_entry.set_text("がくせい")
        self.window.trigger_fetch_audio(auto_triggered=True)
        self.assertIsNotNone(self.window._audio_path)
        self.window.trigger_add_to_anki()
        self.assertEqual(len(updated_calls), 1)

        # 3) User explicitly clicked audio clear button -> skips post-add audio patch
        self.window.clear_fields()
        self.window.expression_entry.set_text("学生")
        self.window.reading_entry.set_text("がくせい")
        self.window.trigger_fetch_audio(auto_triggered=True)
        self.assertIsNotNone(self.window._audio_path)
        self.window._on_clear_audio_clicked()
        self.assertIsNone(self.window._audio_path)
        self.window.trigger_add_to_anki()
        self.assertEqual(len(updated_calls), 1)

        # 4) Switching expression clears stale fetched audio so word B never gets word A's audio
        self.window.clear_fields()
        self.window.expression_entry.set_text("学生")
        self.window.reading_entry.set_text("がくせい")
        self.window.trigger_fetch_audio(auto_triggered=True)
        self.assertIsNotNone(self.window._audio_path)
        self.window.expression_entry.set_text("先生")
        self.assertIsNone(self.window._audio_path)

        # 5) Pure sentence card -> skips word audio backfill
        self.window.clear_fields()
        self.window.set_card_type(CardType.SENTENCE)
        _set_text(self.window.sentence_view, "私は学生です。")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(updated_calls), 1)

        # 6) Audio disabled in config (audio_source == "none") -> skips backfill
        self.config.audio_source = "none"
        self.window.clear_fields()
        self.window.set_card_type(CardType.VOCAB)
        self.window.expression_entry.set_text("日本")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(updated_calls), 1)

    def test_quick_add_enriches_audio_in_background(self) -> None:
        import threading

        updated_calls: list[tuple[int, dict[str, str], str | None]] = []
        done = threading.Event()

        def fake_store(path: Path | str, filename: str | None = None) -> str:
            return filename or Path(path).name

        def fake_update(note_id: int, fields: dict[str, str], model_name: str | None = None) -> None:
            updated_calls.append((note_id, dict(fields), model_name))
            done.set()

        self.anki.store_media_file_from_path = fake_store  # type: ignore[attr-defined]
        self.anki.update_note_fields = fake_update  # type: ignore[attr-defined]
        app = HirobaApplication(config=self.config, services=self.services)
        res = app._bridge_on_quick_add(
            CapturePayload(
                expression="中国人",
                sentence="私は中国人です。",
                title="Test Page",
                url="https://example.com",
            )
        )
        self.assertTrue(res["ok"])
        self.assertTrue(done.wait(timeout=3.0))
        self.assertEqual(len(updated_calls), 1)
        nid, patched, model_name = updated_calls[0]
        self.assertEqual(nid, res["note_id"])
        self.assertEqual(model_name, "Lapis")
        self.assertIn("ExpressionAudio", patched)
        self.assertTrue(patched["ExpressionAudio"].startswith("[sound:中国人_"))

    def test_regression_test_llm_connection_no_name_error(self) -> None:
        """SettingsWindow._test_llm_connection must use deepcopy without NameError."""
        sw = SettingsWindow(services=self.services, transient_for=self.window)
        try:
            sw._test_llm_connection()
            self.assertIn("Connected", sw.llm_test_row.get_subtitle() or "")
            self.assertTrue(sw.llm_test_btn.get_sensitive())
        finally:
            sw.destroy()
            _flush_gtk_events()

    def test_regression_apply_compound_fill_summary_only_component(self) -> None:
        """_apply_compound_fill must construct TermEntry cleanly for summary-only components."""
        res = LookupResult(
            query="中国人",
            exact_entries=[],
            components=[
                CompoundComponent(
                    text="中国",
                    reading="ちゅうごく",
                    furigana="中国[ちゅうごく]",
                    summary="China",
                    entries=[],
                ),
                CompoundComponent(
                    text="人",
                    reading="じん",
                    furigana="人[じん]",
                    summary="person",
                    entries=[],
                ),
            ],
            suggested_reading="ちゅうごくじん",
            suggested_furigana="中国人[ちゅうごくじん]",
            is_compound_fallback=True,
        )
        self.window.clear_fields()
        self.window.expression_entry.set_text("中国人")
        self.window._apply_compound_fill(res, include_reading=True, auto_fetch_audio=False)
        self.assertEqual(self.window.reading_entry.get_text(), "ちゅうごくじん")
        self.assertIn("China", _get_text(self.window.glossary_view))
        self.assertIn("person", _get_text(self.window.glossary_view))

    def test_regression_apply_to_config_out_of_range_card_type_and_bridge_token(self) -> None:
        """apply_to_config falls back to CardType.VOCAB on invalid selection and persists bridge_token."""
        sw = SettingsWindow(services=self.services, transient_for=self.window)
        try:
            sw.default_card_type_row.set_selected(Gtk.INVALID_LIST_POSITION)
            sw.bridge_token_row.set_text("  secret-bridge-token  ")
            cfg = sw.apply_to_config()
            self.assertEqual(cfg.default_card_type, CardType.VOCAB.value)
            self.assertEqual(cfg.bridge_token, "secret-bridge-token")
            self.assertEqual(self.config.bridge_token, "secret-bridge-token")
        finally:
            sw.destroy()
            _flush_gtk_events()

    def test_regression_dictionary_page_overlapping_ops_destroy_guard_and_toggle_subtitles(self) -> None:
        """Overlapping dict_op restores all buttons, guards progress after destroy, and updates subtitles."""
        deferred: list[tuple[Any, Any, Any]] = []
        captured_progress: list[Any] = []
        priorities_calls: list[list[int]] = []

        class ProgressMockDB(MockDictDB):
            def import_zip(self, zip_path: Path | str, progress_cb=None) -> DictionaryInfo:
                captured_progress.append(progress_cb)
                if progress_cb is not None:
                    progress_cb(0.5, "halfway")
                return DictionaryInfo(
                    id=10, title="Imported ZIP", revision="1", format_version=3, term_count=42
                )

            def add_mdx(self, mdx_path: Path | str, progress_cb=None) -> DictionaryInfo:
                captured_progress.append(progress_cb)
                return DictionaryInfo(
                    id=11,
                    title="Mounted MDX",
                    revision="1",
                    format_version=3,
                    term_count=99,
                    source_type="mdx",
                    source_path=str(mdx_path),
                )

            def set_priorities(self, ordered_ids: list[int]) -> None:
                priorities_calls.append(list(ordered_ids))
                for idx, did in enumerate(ordered_ids):
                    self.set_priority(did, idx)

        def _deferred_run(work, ok=None, err=None):
            res = work()
            deferred.append((res, ok, err))

        db = ProgressMockDB()
        services = UIServices(
            config=AppConfig(),
            db=db,
            audio_detect_fn=lambda _c: {},
            run_async=_deferred_run,
        )
        sw = SettingsWindow(services=services)
        deferred.clear()  # discard initial audio probe task
        try:
            # 1) _toggle_dict updates BOTH manage and sort overview subtitles
            sw._toggle_dict(1, False)
            self.assertIn("已启用 1 / 共 2 本", sw.dict_manage_nav_row.get_subtitle() or "")
            self.assertNotIn("JMdict", sw.dict_sort_nav_row.get_subtitle() or "")
            self.assertIn("Kanjium Pitch", sw.dict_sort_nav_row.get_subtitle() or "")

            # 2) Reordering uses batch set_priorities when available
            sw._move_dict(db.list_dictionaries(), 1, -1)
            self.assertEqual(len(priorities_calls), 1)
            self.assertEqual(priorities_calls[0], [2, 1])

            # 3) Starting import_zip disables ALL 3 import/scan buttons
            sw.import_dictionary_async(self.tmp_path / "a.zip")
            self.assertFalse(sw.import_dict_btn.get_sensitive())
            self.assertFalse(sw.add_mdx_btn.get_sensitive())
            self.assertFalse(sw.scan_mdx_folder_btn.get_sensitive())

            # 4) Overlapping add_mdx supersedes op1; flushing op1 (discard) keeps buttons disabled until op2 finishes
            sw.add_mdx_async(self.tmp_path / "b.mdx")
            res1, ok1, _err1 = deferred.pop(0)
            ok1(res1)
            self.assertFalse(sw.import_dict_btn.get_sensitive())
            res2, ok2, _err2 = deferred.pop(0)
            ok2(res2)
            self.assertTrue(sw.import_dict_btn.get_sensitive())
            self.assertTrue(sw.add_mdx_btn.get_sensitive())
            self.assertTrue(sw.scan_mdx_folder_btn.get_sensitive())
            self.assertFalse(sw.import_progress_row.get_visible())

            # 5) Invalidating a lone in-flight dict_op restores all buttons via on_discard
            sw.import_dictionary_async(self.tmp_path / "c.zip")
            self.assertFalse(sw.import_dict_btn.get_sensitive())
            sw._tasks.invalidate("dict_op")
            res3, ok3, _err3 = deferred.pop(0)
            ok3(res3)
            self.assertTrue(sw.import_dict_btn.get_sensitive())
            self.assertTrue(sw.add_mdx_btn.get_sensitive())
            self.assertTrue(sw.scan_mdx_folder_btn.get_sensitive())
            self.assertFalse(sw.import_progress_row.get_visible())
        finally:
            sw.destroy()

        # 6) Progress callback invoked after destroy must be safely ignored
        self.assertTrue(sw._destroyed)
        for cb in captured_progress:
            if cb is not None:
                cb(0.9, "after destroy")
        _flush_gtk_events()

    def test_regression_log_and_settings_window_destroy_cleanup(self) -> None:
        """Programmatic destroy() cleans up LogWindow listeners/timers and SettingsWindow backfill tasks."""
        from unittest.mock import patch

        from hiroba.logging_utils import get_log_buffer

        buf = get_log_buffer()
        before_listeners = len(buf._listeners)
        log_win = self.window.open_logs()
        self.assertIs(self.window._log_window, log_win)
        self.assertEqual(len(buf._listeners), before_listeners + 1)
        log_win._on_new_log_line("sample log line")
        self.assertIsNotNone(log_win._flush_source_id)

        log_win.destroy()
        _flush_gtk_events()
        self.assertTrue(log_win._closed)
        self.assertIsNone(log_win._flush_source_id)
        self.assertEqual(len(buf._listeners), before_listeners)
        self.assertIsNone(self.window._log_window)

        # SettingsWindow programmatic destroy cancels backfill via TaskHandle.cancel_event
        captured_cancel: list[Any] = []
        saved_calls: list[AppConfig] = []

        def _fake_backfill(**kwargs: Any) -> dict[str, int]:
            captured_cancel.append(kwargs.get("cancel_event"))
            return {"total": 0, "updated": 0}

        deferred_tasks: list[tuple[Any, Any, Any]] = []

        def _defer_backfill(work, ok=None, err=None):
            deferred_tasks.append((work, ok, err))

        services = UIServices(
            config=AppConfig(),
            anki=self.anki,
            llm=self.llm,
            audio=self.audio,
            audio_detect_fn=lambda _c: {},
            run_async=_defer_backfill,
        )
        sw = SettingsWindow(services=services, on_saved=saved_calls.append)
        deferred_tasks.clear()  # discard initial audio probe task
        try:
            # Toggling audio source does NOT trigger on_saved / toast spam
            sw._toggle_audio_source("jpod101", False)
            self.assertEqual(saved_calls, [])

            with patch("hiroba.ui.services.backfill_hiroba_pitch_and_audio", side_effect=_fake_backfill):
                sw._run_backfill_pitch()
                self.assertEqual(len(deferred_tasks), 1)
                work_fn, _ok, _err = deferred_tasks[0]
                work_fn()
            self.assertEqual(len(captured_cancel), 1)
            cancel_ev = captured_cancel[0]
            self.assertIsNotNone(cancel_ev)
            self.assertFalse(cancel_ev.is_set())
        finally:
            sw.destroy()
            _flush_gtk_events()

        self.assertTrue(sw._destroyed)
        self.assertTrue(captured_cancel[0].is_set())

    def test_regression_clear_word_fields_clears_sense_pick_buttons_and_sentence_heuristic(self) -> None:
        """_clear_word_fields clears _sense_pick_buttons; _is_sentence_text handles long single English words."""
        self.window._sense_pick_buttons.append((Gtk.Button(label="sense"), "[noun] test"))
        self.assertEqual(len(self.window._sense_pick_buttons), 1)
        self.window._clear_word_fields()
        self.assertEqual(self.window._sense_pick_buttons, [])

        # Without lookup_engine, single long English word must NOT be misclassified as a sentence
        orig_engine = self.window.services.lookup_engine
        self.window.services.lookup_engine = None
        try:
            self.assertFalse(self.window._is_sentence_text("extraordinary"))
            self.assertFalse(self.window._is_sentence_text("internationalization"))
            self.assertTrue(self.window._is_sentence_text("She read an extraordinary book yesterday."))
            self.assertTrue(self.window._is_sentence_text("今日はとても良い天気ですね。"))
        finally:
            self.window.services.lookup_engine = orig_engine

    def test_regression_app_bridge_lookup_sentence_client_close_and_sentence_quick_add(self) -> None:
        """HirobaApplication forwards sentence to lookup, closes replaced clients, and enriches quick-add sentences."""
        import threading

        seen_lookups: list[tuple[str, str]] = []

        class SentenceLookupEngine:
            def lookup(self, text: str, max_results: int = 20, *, sentence: str = "") -> LookupResult:
                seen_lookups.append((text, sentence))
                return LookupResult(query=text)

        closed: list[str] = []
        stopped_playback = False

        class ClosableClient:
            def __init__(self, tag: str) -> None:
                self.tag = tag

            def close(self) -> None:
                closed.append(self.tag)

            def stop_playback(self) -> None:
                nonlocal stopped_playback
                stopped_playback = True

        tr_done = threading.Event()
        updated_fields: list[dict[str, str]] = []
        self.anki.update_note_fields = lambda _nid, fields, model_name=None: (  # type: ignore[attr-defined]
            updated_fields.append(dict(fields)),
            tr_done.set(),
        )
        self.llm.translate_sentence = lambda s, **_kw: f"译：{s}"  # type: ignore[attr-defined]
        self.config.llm_api_key = "sk-test"
        self.config.llm_auto_translate_sentence_after_add = True

        services = UIServices(
            config=self.config,
            lookup_engine=SentenceLookupEngine(),
            anki=self.anki,
            llm=self.llm,
            audio=ClosableClient("audio0"),
            run_async=_sync_run_async,
        )
        app = HirobaApplication(config=self.config, services=services)

        # 1) _bridge_lookup forwards sentence kwarg
        app._bridge_lookup("pretend", sentence="Annie loved pretend thing.")
        self.assertEqual(seen_lookups, [("pretend", "Annie loved pretend thing.")])

        # 2) _bridge_on_quick_add triggers whole-sentence translation parity
        res = app._bridge_on_quick_add(
            CapturePayload(
                expression="今日は良い天気ですね。",
                sentence="今日は良い天気ですね。",
                is_sentence=True,
                card_type="sentence",
            )
        )
        self.assertTrue(res["ok"])
        self.assertTrue(tr_done.wait(timeout=3.0))
        self.assertEqual(updated_fields, [{"MainDefinition": "译：今日は良い天気ですね。"}])

        # 3) _on_shutdown stops audio playback and closes clients
        services.anki = ClosableClient("anki0")
        services.llm = ClosableClient("llm0")
        app._on_shutdown(app)
        self.assertTrue(stopped_playback)
        self.assertIn("audio0", closed)
        self.assertIn("anki0", closed)
        self.assertIn("llm0", closed)

    def test_undo_after_add_deletes_anki_note_and_restores_full_form(self) -> None:
        audio_file = self.tmp_path / "chugokujin.mp3"
        audio_file.write_bytes(b"ID3fake")
        pic_file = self.tmp_path / "scene.png"
        pic_file.write_bytes(b"\x89PNG\r\n\x1a\n")

        self.window.set_selected_deck("japanese::mining")
        self.window.set_card_type(CardType.WORD_AND_SENTENCE)
        self.window.expression_entry.set_text("中国人")
        self.window.reading_entry.set_text("ちゅうごくじん")
        self.window.furigana_entry.set_text("中[ちゅう]国[ごく]人[じん]")
        self.window.pitch_entry.set_text("4")
        _set_text(self.window.main_def_view, "中国人，中国籍人士")
        _set_text(self.window.sentence_view, "私は<b>中国人</b>です。")
        self.window.sentence_furigana_entry.set_text("私[わたし]は<b>中国人[ちゅうごくじん]</b>です。")
        _set_text(self.window.glossary_view, "<ol><li>Chinese person</li></ol>")
        self.window.hint_entry.set_text("国籍")
        self.window.misc_info_entry.set_text("NHK News")
        self.window.tags_entry.set_text("hiroba news")
        self.window.set_audio_attachment(audio_file)
        self.window._audio_attached_source = "jpod101"
        self.window._audio_attached_expr = "中国人"
        self.window._audio_attached_reading = "ちゅうごくじん"
        self.window.set_picture_attachment(pic_file, detail="截图 100x50")
        self.window.picture_attach_check.set_active(True)

        self.assertFalse(self.window.undo_btn.get_visible())

        self.window.trigger_add_to_anki()
        self.assertEqual(len(self.anki.added_notes), 1)
        self.assertEqual(self.window.expression_entry.get_text(), "")
        self.assertTrue(self.window.undo_btn.get_visible())
        self.assertEqual(len(self.window._anki_undo_stack), 1)

        # Simulate pressing Ctrl+Z right after adding (even with text input focused)
        self.window._is_text_input_focused = lambda: True  # type: ignore[method-assign]
        handled = self.window._on_undo_shortcut_activated(is_ctrl_z=True)
        self.assertTrue(handled)
        self.assertEqual(self.anki.deleted_notes, [[1700000001]])
        self.assertFalse(self.window.undo_btn.get_visible())
        self.assertEqual(len(self.window._anki_undo_stack), 0)

        # Verify every field and attachment was faithfully restored
        self.assertEqual(self.window.expression_entry.get_text(), "中国人")
        self.assertEqual(self.window.reading_entry.get_text(), "ちゅうごくじん")
        self.assertEqual(self.window.furigana_entry.get_text(), "中[ちゅう]国[ごく]人[じん]")
        self.assertTrue(self.window._furigana_manual)
        self.assertEqual(self.window.pitch_entry.get_text(), "4")
        self.assertEqual(_get_text(self.window.main_def_view), "中国人，中国籍人士")
        self.assertEqual(_get_text(self.window.sentence_view), "私は<b>中国人</b>です。")
        self.assertEqual(
            self.window.sentence_furigana_entry.get_text(),
            "私[わたし]は<b>中国人[ちゅうごくじん]</b>です。",
        )
        self.assertEqual(_get_text(self.window.glossary_view), "<ol><li>Chinese person</li></ol>")
        self.assertEqual(self.window.hint_entry.get_text(), "国籍")
        self.assertEqual(self.window.misc_info_entry.get_text(), "NHK News")
        self.assertEqual(self.window.tags_entry.get_text(), "hiroba news")
        self.assertEqual(self.window.get_card_type(), CardType.WORD_AND_SENTENCE)
        self.assertEqual(self.window.get_selected_deck(), "japanese::mining")
        self.assertEqual(self.window._audio_path, str(audio_file))
        self.assertTrue(self.window.audio_badge_box.get_visible())
        self.assertEqual(self.window._picture_path, str(pic_file))
        self.assertTrue(self.window.picture_revealer.get_reveal_child())
        self.assertTrue(self.window.picture_attach_check.get_active())

    def test_undo_ctrl_z_defers_to_text_undo_when_editing_new_card(self) -> None:
        self.window.expression_entry.set_text("食べる")
        _set_text(self.window.main_def_view, "吃")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(self.anki.added_notes), 1)

        # User starts typing a brand-new card inside a focused text input
        self.window.expression_entry.set_text("飲む")
        self.window._is_text_input_focused = lambda: True  # type: ignore[method-assign]

        # Plain Ctrl+Z must defer (return False) so GTK handles text editing undo
        self.assertFalse(self.window._on_undo_shortcut_activated(is_ctrl_z=True))
        self.assertEqual(self.anki.deleted_notes, [])
        self.assertEqual(self.window.expression_entry.get_text(), "飲む")

        # Custom non-Ctrl+Z shortcut (or clicking undo_btn) still undoes the Anki note
        self.assertTrue(self.window._on_undo_shortcut_activated(is_ctrl_z=False))
        self.assertEqual(self.anki.deleted_notes, [[1700000001]])
        self.assertEqual(self.window.expression_entry.get_text(), "食べる")

    def test_undo_works_with_keep_sentence_and_english_mode(self) -> None:
        # 1) Keep-sentence mode: Ctrl+Z right after add restores word fields + bolded sentence
        self.window.keep_sentence_btn.set_active(True)
        _set_text(self.window.sentence_view, "私は<b>中国人</b>です。")
        self.window.expression_entry.set_text("中国人")
        _set_text(self.window.main_def_view, "Chinese")
        self.window.trigger_add_to_anki()
        self.assertEqual(self.window.expression_entry.get_text(), "")
        self.assertEqual(_get_text(self.window.sentence_view), "私は中国人です。")

        self.window._is_text_input_focused = lambda: True  # type: ignore[method-assign]
        self.assertTrue(self.window._on_undo_shortcut_activated(is_ctrl_z=True))
        self.assertEqual(self.anki.deleted_notes, [[1700000001]])
        self.assertEqual(self.window.expression_entry.get_text(), "中国人")
        self.assertEqual(_get_text(self.window.sentence_view), "私は<b>中国人</b>です。")
        self.window.keep_sentence_btn.set_active(False)

        # 2) English mode: restores language_mode, POS, sentence translation, and English deck
        self.window.set_language_mode("en")
        self.window.expression_entry.set_text("ephemeral")
        self.window.reading_entry.set_text("/ɪˈfemərəl/")
        self.window.pos_entry.set_text("adj.")
        _set_text(self.window.main_def_view, "短暂的")
        _set_text(self.window.sentence_view, "Fame is <b>ephemeral</b>.")
        self.window.sentence_translation_entry.set_text("名声是短暂的。")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(self.anki.added_notes), 2)

        self.window.set_language_mode("ja")  # even if switched away before undo
        self.assertTrue(self.window.trigger_undo_last_add())
        self.assertEqual(self.anki.deleted_notes[-1], [1700000002])
        self.assertEqual(self.window.get_language_mode(), "en")
        self.assertEqual(self.window.expression_entry.get_text(), "ephemeral")
        self.assertEqual(self.window.pos_entry.get_text(), "adj.")
        self.assertEqual(self.window.sentence_translation_entry.get_text(), "名声是短暂的。")

    def test_undo_toast_expected_note_id_and_delete_failure_preserves_stack(self) -> None:
        # Add two notes
        self.window.expression_entry.set_text("第一")
        self.window.trigger_add_to_anki()
        self.window.expression_entry.set_text("第二")
        self.window.trigger_add_to_anki()
        self.assertEqual(len(self.window._anki_undo_stack), 2)

        # Undo second note via Ctrl+Z
        self.assertTrue(self.window.trigger_undo_last_add())
        self.assertEqual(self.anki.deleted_notes, [[1700000002]])
        self.assertEqual(self.window.expression_entry.get_text(), "第二")

        # Clicking stale toast button for note #2 must NOT delete note #1
        self.assertFalse(self.window.trigger_undo_last_add(expected_note_id=1700000002))
        self.assertEqual(self.anki.deleted_notes, [[1700000002]])
        self.assertEqual(len(self.window._anki_undo_stack), 1)

        # If AnkiConnect delete_notes fails, keep entry in stack and do not overwrite form
        orig_delete = self.anki.delete_notes

        def _fail_delete(_ids: list[int]) -> None:
            raise RuntimeError("Failed to connect to AnkiConnect")

        self.anki.delete_notes = _fail_delete  # type: ignore[method-assign]
        try:
            self.window.trigger_undo_last_add()
        finally:
            self.anki.delete_notes = orig_delete  # type: ignore[method-assign]

        self.assertEqual(len(self.window._anki_undo_stack), 1)
        self.assertEqual(self.window._anki_undo_stack[0].note_id, 1700000001)
        self.assertEqual(self.window.expression_entry.get_text(), "第二")
        self.assertTrue(self.window.undo_btn.get_visible())
        self.assertTrue(self.window.undo_btn.get_sensitive())

        # Retry succeeds once AnkiConnect recovers
        self.assertTrue(self.window.trigger_undo_last_add())
        self.assertEqual(self.anki.deleted_notes[-1], [1700000001])
        self.assertEqual(self.window.expression_entry.get_text(), "第一")
        self.assertFalse(self.window.undo_btn.get_visible())

    @staticmethod
    def _run_sync(fn, ok=None, err=None):
        try:
            res = fn()
        except Exception as exc:
            if err is not None:
                err(exc)
            return
        if ok is not None:
            ok(res)


if __name__ == "__main__":
    unittest.main()
