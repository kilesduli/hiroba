"""Unit tests for Hiroba backend services (Anki, LLM, OCR, Audio, Bridge)."""

from __future__ import annotations

import base64
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
from PIL import Image, ImageDraw

from hiroba.anki import AnkiConnectClient, AnkiConnectError
from hiroba.audio import AudioError, AudioService, RecordingSession
from hiroba.bridge import BridgeServer
from hiroba.config import AppConfig
from hiroba.llm import LLMClient, LLMError
from hiroba.models import (
    CapturePayload,
    CardType,
    CompoundComponent,
    LapisNoteDraft,
    LookupResult,
    TermEntry,
)
from hiroba.ocr import (
    ScreenshotError,
    capture_area_screenshot,
    detect_available_backends,
    get_clipboard_image,
    run_ocr,
)
from hiroba.ocr.screenshot import _UserCancelledError

LAPIS_22_FIELDS = [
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


def _mock_response(
    status_code: int = 200,
    json_data: object = None,
    content: bytes = b"",
    headers: dict[str, str] | None = None,
    text: str = "",
) -> mock.Mock:
    resp = mock.Mock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.content = content
    resp.text = text or (json.dumps(json_data) if json_data is not None else "")
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("No JSON payload")
    return resp


def _make_png_bytes(size: tuple[int, int] = (120, 40), text: str = "") -> bytes:
    img = Image.new("RGB", size, color="white")
    if text:
        draw = ImageDraw.Draw(img)
        draw.text((10, 10), text, fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestAnkiConnectClient(unittest.TestCase):
    def setUp(self) -> None:
        self.client = AnkiConnectClient(
            url="http://127.0.0.1:8765",
            api_key="secret-key",
            timeout=5.0,
        )

    @mock.patch("hiroba.anki.client.requests.post")
    def test_basic_queries_and_field_caching(self, mock_post: mock.Mock) -> None:
        mock_post.side_effect = [
            _mock_response(json_data={"result": 6, "error": None}),
            _mock_response(json_data={"result": 6, "error": None}),
            _mock_response(json_data={"result": ["japanese", "Default"], "error": None}),
            _mock_response(json_data={"result": ["Lapis", "Basic"], "error": None}),
            _mock_response(json_data={"result": LAPIS_22_FIELDS, "error": None}),
        ]

        self.assertEqual(self.client.version(), 6)
        self.assertTrue(self.client.is_connected())
        self.assertEqual(self.client.deck_names(), ["japanese", "Default"])
        self.assertEqual(self.client.model_names(), ["Lapis", "Basic"])

        fields_first = self.client.model_field_names("Lapis")
        fields_second = self.client.model_field_names("Lapis")
        self.assertEqual(fields_first, LAPIS_22_FIELDS)
        self.assertEqual(fields_second, LAPIS_22_FIELDS)
        # Fifth call fetched modelFieldNames; second call used cache.
        self.assertEqual(mock_post.call_count, 5)

        # Verify API key & v6 were included
        first_payload = mock_post.call_args_list[0].kwargs["json"]
        self.assertEqual(first_payload["version"], 6)
        self.assertEqual(first_payload["key"], "secret-key")

    @mock.patch("hiroba.anki.client.requests.post")
    def test_is_connected_false_on_network_error(self, mock_post: mock.Mock) -> None:
        mock_post.side_effect = requests.ConnectionError("refused")
        self.assertFalse(self.client.is_connected())

    @mock.patch("hiroba.anki.client.requests.post")
    def test_error_response_raises(self, mock_post: mock.Mock) -> None:
        mock_post.return_value = _mock_response(
            json_data={"result": None, "error": "cannot create note because it is a duplicate"}
        )
        with self.assertRaises(AnkiConnectError) as ctx:
            self.client.invoke("addNote", note={})
        self.assertIn("duplicate", str(ctx.exception))

    @mock.patch("hiroba.anki.client.requests.post")
    def test_find_duplicates_escapes_query(self, mock_post: mock.Mock) -> None:
        mock_post.return_value = _mock_response(json_data={"result": [101, 202], "error": None})
        ids = self.client.find_duplicates('中国"人', deck_name="japanese", model_name="Lapis")
        self.assertEqual(ids, [101, 202])
        sent = mock_post.call_args.kwargs["json"]["params"]["query"]
        self.assertIn('Expression:"中国\\"人"', sent)
        self.assertIn('deck:"japanese"', sent)
        self.assertIn('note:"Lapis"', sent)

    def test_card_type_flags_and_22_lapis_fields(self) -> None:
        cases = {
            CardType.VOCAB: set(),
            CardType.WORD_AND_SENTENCE: {"IsWordAndSentenceCard"},
            CardType.SENTENCE: {"IsSentenceCard"},
            CardType.CLICK: {"IsClickCard"},
            CardType.AUDIO: {"IsAudioCard"},
        }
        flag_fields = {
            "IsWordAndSentenceCard",
            "IsClickCard",
            "IsSentenceCard",
            "IsAudioCard",
        }
        for card_type, expected_set in cases.items():
            draft = LapisNoteDraft(expression="中国人", card_type=card_type)
            fields = draft.to_anki_fields()
            self.assertEqual(list(fields.keys()), LAPIS_22_FIELDS)
            for flag in flag_fields:
                self.assertEqual(fields[flag], "x" if flag in expected_set else "")

    @mock.patch("hiroba.anki.client.requests.post")
    def test_add_lapis_note_uploads_media_and_sets_tags(self, mock_post: mock.Mock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            expr_audio = tmp_path / "expr.mp3"
            sent_audio = tmp_path / "sent.wav"
            pic_file = tmp_path / "shot.png"
            expr_audio.write_bytes(b"FAKE-MP3-DATA")
            sent_audio.write_bytes(b"FAKE-WAV-DATA")
            pic_file.write_bytes(_make_png_bytes((16, 16)))

            stored_calls: list[dict[str, object]] = []

            def fake_post(url: str, json: dict[str, object], timeout: float) -> mock.Mock:
                action = json["action"]
                params = json.get("params", {})
                if action == "storeMediaFile":
                    stored_calls.append(params)
                    return _mock_response(json_data={"result": params["filename"], "error": None})
                if action == "modelFieldNames":
                    return _mock_response(json_data={"result": LAPIS_22_FIELDS, "error": None})
                if action == "addNote":
                    self._captured_add_note = params["note"]
                    return _mock_response(json_data={"result": 1700000001, "error": None})
                raise AssertionError(f"Unexpected action: {action}")

            mock_post.side_effect = fake_post

            draft = LapisNoteDraft(
                deck_name="japanese",
                model_name="Lapis",
                expression="中国人",
                expression_furigana="中国人[ちゅうごくじん]",
                expression_reading="ちゅうごくじん",
                main_definition="中国人",
                sentence="私は中国人です。",
                card_type=CardType.WORD_AND_SENTENCE,
                expression_audio_path=str(expr_audio),
                sentence_audio_path=str(sent_audio),
                picture_path=str(pic_file),
                tags=["hiroba", "vocab"],
            )
            note_id = self.client.add_lapis_note(draft, allow_duplicate=True)
            self.assertEqual(note_id, 1700000001)
            self.assertEqual(len(stored_calls), 3)

            # Verify base64 content of first upload
            self.assertEqual(
                base64.b64decode(stored_calls[0]["data"]),
                b"FAKE-MP3-DATA",
            )
            self.assertTrue(str(stored_calls[0]["filename"]).startswith("hiroba_"))
            self.assertTrue(str(stored_calls[0]["filename"]).endswith(".mp3"))

            fields = self._captured_add_note["fields"]
            self.assertEqual(set(fields.keys()), set(LAPIS_22_FIELDS))
            self.assertEqual(fields["ExpressionAudio"], f"[sound:{stored_calls[0]['filename']}]")
            self.assertEqual(fields["SentenceAudio"], f"[sound:{stored_calls[1]['filename']}]")
            self.assertEqual(fields["Picture"], f'<img src="{stored_calls[2]["filename"]}">')
            self.assertEqual(fields["IsWordAndSentenceCard"], "x")
            self.assertTrue(self._captured_add_note["options"]["allowDuplicate"])

    @mock.patch("hiroba.anki.client.requests.post")
    def test_add_lapis_note_filters_to_custom_model_fields(self, mock_post: mock.Mock) -> None:
        subset_fields = ["Expression", "ExpressionReading", "MainDefinition", "Sentence"]

        def fake_post(url: str, json: dict[str, object], timeout: float) -> mock.Mock:
            action = json["action"]
            if action == "modelFieldNames":
                return _mock_response(json_data={"result": subset_fields, "error": None})
            if action == "addNote":
                self._captured_note = json["params"]["note"]
                return _mock_response(json_data={"result": 999, "error": None})
            raise AssertionError(f"Unexpected action: {action}")

        mock_post.side_effect = fake_post
        draft = LapisNoteDraft(
            model_name="LapisLite",
            expression="食べる",
            expression_reading="たべる",
            main_definition="吃",
            sentence="リンゴを食べる。",
            misc_info="should be dropped",
        )
        note_id = self.client.add_lapis_note(draft)
        self.assertEqual(note_id, 999)
        self.assertEqual(set(self._captured_note["fields"].keys()), set(subset_fields))
        self.assertNotIn("MiscInfo", self._captured_note["fields"])

    @mock.patch("hiroba.anki.client.requests.post")
    def test_delete_notes_invokes_anki_connect(self, mock_post: mock.Mock) -> None:
        mock_post.return_value = _mock_response(json_data={"result": None, "error": None})

        # Empty list should be a no-op without sending any HTTP request
        self.client.delete_notes([])
        mock_post.assert_not_called()

        self.client.delete_notes([1700000001, 1700000002])
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["action"], "deleteNotes")
        self.assertEqual(payload["params"], {"notes": [1700000001, 1700000002]})

    def test_lapis_multiline_fields_convert_newlines_to_br(self) -> None:
        from hiroba.models import TermEntry, text_to_anki_html
        from hiroba.ui.services import summarize_entry_text

        main_def = (
            "がく‐せい［学生］⟨名⟩\n"
            "◯ 学校で教育を受けている人。\n"
            "▲ 「～生活・～証」大学生活・学生证\n"
            "▶ふつう、中学・高校生は「生徒」として区別する。"
        )
        glossary_html = (
            '<div class="yomitan-glossary">\n'
            "<ol>\n<li>item 1</li>\n</ol>\n</div>"
        )
        draft = LapisNoteDraft(
            expression="学生",
            main_definition=main_def,
            sentence="私は<b>学生</b>です。\nよろしくお願いします。",
            glossary=glossary_html,
            hint="第一行\n第二行",
        )
        fields = draft.to_anki_fields()
        self.assertEqual(
            fields["MainDefinition"],
            "がく‐せい［学生］⟨名⟩<br>◯ 学校で教育を受けている人。<br>"
            "▲ 「～生活・～証」大学生活・学生证<br>▶ふつう、中学・高校生は「生徒」として区別する。",
        )
        self.assertEqual(
            fields["Sentence"],
            "私は<b>学生</b>です。<br>よろしくお願いします。",
        )
        # Structured HTML glossary must stay intact without injecting <br>
        self.assertEqual(fields["Glossary"], glossary_html)
        self.assertEqual(fields["Hint"], "第一行<br>第二行")

        # Mixed <br> and \n should not duplicate <br>
        self.assertEqual(text_to_anki_html("A<br>\nB\nC"), "A<br>B<br>C")

        # MDX-style multi-block entries should join with newlines, short glosses with ；
        mdx_entry = TermEntry(
            expression="学生",
            reading="がくせい",
            dictionary="小学館日中辞典",
            glossary_text=["がくせい【学生】", "学生xuésheng．", "小・中・高等学校も“学生”という．"],
        )
        self.assertEqual(
            summarize_entry_text(mdx_entry),
            "がくせい【学生】\n学生xuésheng．\n小・中・高等学校も“学生”という．",
        )
        short_entry = TermEntry(
            expression="学生",
            reading="がくせい",
            dictionary="JMdict",
            glossary_text=["student", "pupil"],
        )
        self.assertEqual(summarize_entry_text(short_entry), "student；pupil")


class TestLLMClient(unittest.TestCase):
    def setUp(self) -> None:
        self.config = AppConfig(
            llm_base_url="https://api.example.com/v1",
            llm_api_key="sk-test-123",
            llm_model="gpt-4o-mini",
            llm_vision_model="gpt-4o",
            llm_target_lang="简体中文",
        )
        self.client = LLMClient(self.config)

    @mock.patch("hiroba.llm.client.requests.post")
    def test_analyze_expression_parses_fenced_and_think_json(self, mock_post: mock.Mock) -> None:
        raw_content = (
            "<think>Let's break down 中国人 into 中国 + 人.</think>\n"
            "```json\n"
            "{\n"
            '  "reading": "ちゅうごくじん",\n'
            '  "furigana": "中国人[ちゅうごくじん]",\n'
            '  "main_definition": "中国人",\n'
            '  "glossary_html": "<div><b>中国</b>（中国）+ <b>人</b>（人）</div>",\n'
            '  "sentence_translation": "我是中国人。",\n'
            '  "sentence_furigana": "私[わたし]は 中国人[ちゅうごくじん]です。",\n'
            '  "pitch_hint": "4 (中高)",\n'
            '  "notes": "表示国籍时后缀「人」读作じん",\n'
            "}\n"
            "```"
        )
        mock_post.return_value = _mock_response(
            json_data={"choices": [{"message": {"content": raw_content}}]}
        )

        result = self.client.analyze_expression("中国人", sentence="私は中国人です。")
        self.assertEqual(result.expression, "中国人")
        self.assertEqual(result.reading, "ちゅうごくじん")
        self.assertEqual(result.furigana, "中国人[ちゅうごくじん]")
        self.assertEqual(result.main_definition, "中国人")
        self.assertIn("中国", result.glossary_html)
        self.assertEqual(result.sentence_translation, "我是中国人。")
        self.assertEqual(result.pitch_hint, "4 (中高)")
        self.assertEqual(result.raw_response, raw_content)

        # Verify Authorization header and endpoint
        call_args = mock_post.call_args
        self.assertEqual(call_args.args[0], "https://api.example.com/v1/chat/completions")
        self.assertEqual(call_args.kwargs["headers"]["Authorization"], "Bearer sk-test-123")

    @mock.patch("hiroba.llm.client.requests.post")
    def test_llm_logs_request_and_response_at_info_and_debug_env(self, mock_post: mock.Mock) -> None:
        import logging
        import os

        from hiroba.logging_utils import resolve_log_level

        mock_post.return_value = _mock_response(
            json_data={
                "choices": [{"message": {"content": '{"reading":"がくせい","main_definition":"学生"}'}}],
                "usage": {"total_tokens": 42},
            }
        )
        with self.assertLogs("hiroba.llm.client", level="INFO") as cm:
            self.client.analyze_expression("学生")
        joined = "\n".join(cm.output)
        self.assertIn("[LLM请求]", joined)
        self.assertIn("Expression: 学生", joined)
        self.assertIn("促音 (っ / ッ)", joined)
        self.assertIn("拗音", joined)
        self.assertIn("長音 (ー)", joined)
        self.assertIn("[LLM返回]", joined)
        self.assertIn("tokens=42", joined)
        self.assertIn("がくせい", joined)

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_log_level(), logging.INFO)
        with mock.patch.dict(os.environ, {"HIROBA_DEBUG": "1"}, clear=True):
            self.assertEqual(resolve_log_level(), logging.DEBUG)
        with mock.patch.dict(os.environ, {"HIROBA_LOG_LEVEL": "WARNING"}, clear=True):
            self.assertEqual(resolve_log_level(), logging.WARNING)

    @mock.patch("hiroba.llm.client.requests.post")
    def test_analyze_pitch_and_update_note_fields(self, mock_post: mock.Mock) -> None:
        mock_post.return_value = _mock_response(
            json_data={
                "choices": [
                    {
                        "message": {
                            "content": '{"pitch_hint": "5 (中高)", "is_verb_or_adj": false}'
                        }
                    }
                ]
            }
        )
        hint, is_va = self.client.analyze_pitch("十中八九", reading="じっちゅうはっく")
        self.assertEqual(hint, "5 (中高)")
        self.assertFalse(is_va)
        sent_json = mock_post.call_args.kwargs["json"]
        self.assertNotIn("max_tokens", sent_json)
        # Non-DeepSeek providers must not receive DeepSeek's thinking field.
        self.assertNotIn("thinking", sent_json)
        self.assertIn("促音 (っ / ッ)", sent_json["messages"][0]["content"])
        self.assertIn("Moras (7拍): 1:じ 2:っ 3:ちゅ 4:う 5:は 6:っ 7:く", sent_json["messages"][1]["content"])

        from hiroba.yomitan.furigana import split_kana_moras

        self.assertEqual(split_kana_moras("ちゅうごくじん"), ["ちゅ", "う", "ご", "く", "じ", "ん"])

        with mock.patch("hiroba.anki.client.requests.post") as anki_post:
            captured: list[dict] = []

            def fake_anki(url: str, json: dict, timeout: float) -> mock.Mock:
                captured.append(json)
                if json["action"] == "modelFieldNames":
                    return _mock_response(json_data={"result": LAPIS_22_FIELDS, "error": None})
                return _mock_response(json_data={"result": None, "error": None})

            anki_post.side_effect = fake_anki
            ac = AnkiConnectClient()
            ac.update_note_fields(
                1700000099,
                {"PitchPosition": "<span>[5]</span>", "PitchCategories": "nakadaka", "Bogus": "drop"},
                model_name="Lapis",
            )
            upd = [c for c in captured if c["action"] == "updateNoteFields"][0]
            self.assertEqual(upd["params"]["note"]["id"], 1700000099)
            self.assertEqual(
                upd["params"]["note"]["fields"],
                {"PitchPosition": "<span>[5]</span>", "PitchCategories": "nakadaka"},
            )

    @mock.patch("hiroba.llm.client.requests.post")
    def test_analyze_pitch_disables_thinking_on_deepseek(self, mock_post: mock.Mock) -> None:
        config = AppConfig(
            llm_base_url="https://api.deepseek.com/v1",
            llm_api_key="sk-test",
            llm_model="deepseek-flash",
        )
        mock_post.return_value = _mock_response(
            json_data={
                "choices": [
                    {
                        "message": {
                            "content": '{"pitch_hint": "1", "is_verb_or_adj": false}'
                        }
                    }
                ]
            }
        )

        hint, is_va = LLMClient(config).analyze_pitch("毎日", reading="まいにち")

        self.assertEqual(hint, "1")
        self.assertFalse(is_va)
        sent_json = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent_json["thinking"], {"type": "disabled"})
        self.assertEqual(sent_json["temperature"], 0.0)

    @mock.patch("hiroba.llm.client.requests.post")
    def test_analyze_pitch_exponential_backoff_up_to_32s_and_batch_backfill(
        self, mock_post: mock.Mock
    ) -> None:
        from hiroba.ui.services import backfill_hiroba_pitch_accents

        # 1) Transient failures retry with 1, 2, 4 -> succeeds on 4th attempt
        sleeps: list[float] = []
        calls = {"n": 0}

        def fail_three_then_ok(*_a: object, **_kw: object) -> mock.Mock:
            calls["n"] += 1
            if calls["n"] <= 3:
                return _mock_response(status_code=503, text="Service Unavailable")
            return _mock_response(
                json_data={
                    "choices": [{"message": {"content": '{"pitch_hint": "4", "is_verb_or_adj": false}'}}]
                }
            )

        mock_post.side_effect = fail_three_then_ok
        hint, _ = self.client.analyze_pitch("中国人", reading="ちゅうごくじん", sleep_fn=sleeps.append)
        self.assertEqual(hint, "4")
        self.assertEqual(sleeps, [1.0, 2.0, 4.0])

        # 2) Persistent failure exhausts hardcoded backoff 1 -> 2 -> 4 -> 8 -> 16 -> 32s then raises
        sleeps_full: list[float] = []
        mock_post.side_effect = lambda *_a, **_kw: _mock_response(status_code=429, text="Rate limited")
        with self.assertRaises(LLMError):
            self.client.analyze_pitch("学生", reading="がくせい", sleep_fn=sleeps_full.append)
        self.assertEqual(sleeps_full, [1.0, 2.0, 4.0, 8.0, 16.0, 32.0])

        # 3) Batch backfill updates ONLY hiroba Japanese word cards missing PitchPosition
        class FakeAnki:
            def __init__(self) -> None:
                self.queries: list[str] = []
                self.updated: list[tuple[int, dict[str, str]]] = []

            def find_notes(self, query: str) -> list[int]:
                self.queries.append(query)
                return [1, 2, 3, 4]

            def notes_info(self, ids: list[int]) -> list[dict]:
                return [
                    # Eligible Japanese word missing pitch
                    {
                        "noteId": 1,
                        "fields": {
                            "Expression": {"value": "中国人"},
                            "ExpressionReading": {"value": "ちゅうごくじん"},
                            "ExpressionFurigana": {"value": "中国人[ちゅうごくじん]"},
                            "Sentence": {"value": "私は<b>中国人</b>です。"},
                            "IsSentenceCard": {"value": ""},
                            "PitchPosition": {"value": ""},
                        },
                    },
                    # Already has pitch -> skip
                    {
                        "noteId": 2,
                        "fields": {
                            "Expression": {"value": "学生"},
                            "ExpressionReading": {"value": "がくせい"},
                            "IsSentenceCard": {"value": ""},
                            "PitchPosition": {"value": "<span>[0]</span>"},
                        },
                    },
                    # Sentence card -> skip
                    {
                        "noteId": 3,
                        "fields": {
                            "Expression": {"value": "雨が降っている。"},
                            "ExpressionReading": {"value": ""},
                            "IsSentenceCard": {"value": "x"},
                            "PitchPosition": {"value": ""},
                        },
                    },
                    # English word -> skip
                    {
                        "noteId": 4,
                        "fields": {
                            "Expression": {"value": "wooden"},
                            "ExpressionReading": {"value": "/ˈwʊdn/"},
                            "IsSentenceCard": {"value": ""},
                            "PitchPosition": {"value": ""},
                        },
                    },
                ]

            def update_note_fields(
                self, note_id: int, fields: dict[str, str], model_name: str | None = None
            ) -> None:
                self.updated.append((note_id, dict(fields)))

        class FakeLLM:
            def analyze_pitch(self, expression: str, reading: str = "", sentence: str = "") -> tuple[str, bool]:
                return "4", False

        fake_anki = FakeAnki()
        progress_events: list[tuple[int, int, str]] = []
        stats = backfill_hiroba_pitch_accents(
            anki=fake_anki,
            llm=FakeLLM(),
            model_name="Lapis",
            tag="hiroba",
            on_progress=lambda d, t, e: progress_events.append((d, t, e)),
        )
        self.assertEqual(fake_anki.queries, ['tag:hiroba note:"Lapis"'])
        self.assertEqual(stats, {"total": 1, "updated": 1, "skipped": 3, "failed": 0})
        self.assertEqual(progress_events, [(1, 1, "中国人")])
        self.assertEqual(
            fake_anki.updated,
            [(1, {"PitchPosition": "<span>[4]</span>", "PitchCategories": "nakadaka"})],
        )

    @mock.patch("hiroba.llm.client.requests.post")
    def test_analyze_expression_graceful_fallback_on_non_json(self, mock_post: mock.Mock) -> None:
        mock_post.return_value = _mock_response(
            json_data={"choices": [{"message": {"content": "意思是：吃（动词）"}}]}
        )
        result = self.client.analyze_expression("食べる", reading_hint="たべる")
        self.assertEqual(result.reading, "たべる")
        self.assertEqual(result.main_definition, "意思是：吃（动词）")
        self.assertIn("意思是：吃", result.glossary_html)

    @mock.patch("hiroba.llm.client.requests.post")
    def test_ocr_image_resizes_and_formats_vision_payload(self, mock_post: mock.Mock) -> None:
        mock_post.return_value = _mock_response(
            json_data={"choices": [{"message": {"content": "```text\n私は中国人です。\n```"}}]}
        )
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "huge.png"
            Image.new("RGB", (3000, 1500), color="white").save(img_path, format="PNG")

            extracted = self.client.ocr_image(img_path)
            self.assertEqual(extracted, "私は中国人です。")

            payload = mock_post.call_args.kwargs["json"]
            self.assertEqual(payload["model"], "gpt-4o")
            content_parts = payload["messages"][0]["content"]
            self.assertEqual(content_parts[0]["type"], "text")
            self.assertEqual(content_parts[1]["type"], "image_url")
            data_uri = content_parts[1]["image_url"]["url"]
            self.assertTrue(data_uri.startswith("data:image/png;base64,"))

            # Confirm the encoded PNG was resized down to <= 2048px
            decoded = base64.b64decode(data_uri.split(",", 1)[1])
            with Image.open(io.BytesIO(decoded)) as encoded_img:
                self.assertLessEqual(max(encoded_img.size), 2048)

    @mock.patch("hiroba.llm.client.requests.post")
    def test_test_connection_and_local_endpoint_without_api_key(self, mock_post: mock.Mock) -> None:
        local_cfg = AppConfig(
            llm_base_url="http://127.0.0.1:11434/v1",
            llm_api_key="",
            llm_model="qwen2.5:7b",
        )
        mock_post.return_value = _mock_response(
            json_data={"choices": [{"message": {"content": "OK"}}]}
        )
        ok, msg = LLMClient(local_cfg).test_connection()
        self.assertTrue(ok)
        self.assertIn("qwen2.5:7b", msg)
        self.assertNotIn("Authorization", mock_post.call_args.kwargs["headers"])

    def test_remote_endpoint_without_api_key_raises(self) -> None:
        remote_no_key = AppConfig(
            llm_base_url="https://api.openai.com/v1",
            llm_api_key="",
        )
        with self.assertRaises(LLMError):
            LLMClient(remote_no_key).analyze_expression("猫")


class TestOCRAndScreenshot(unittest.TestCase):
    def test_detect_available_backends_reports_all_four(self) -> None:
        cfg = AppConfig(llm_api_key="", llm_base_url="https://api.openai.com/v1")
        with mock.patch("hiroba.ocr.backends._get_tesseract_langs", return_value=["eng", "chi_sim"]):
            with mock.patch("hiroba.ocr.backends.shutil.which", return_value="/usr/bin/tesseract"):
                backends = {b["id"]: b for b in detect_available_backends(cfg)}

        self.assertEqual(
            set(backends.keys()),
            {"vision_llm", "manga_ocr", "rapidocr", "tesseract"},
        )
        self.assertFalse(backends["vision_llm"]["available"])
        self.assertTrue(backends["tesseract"]["available"])
        self.assertIn("eng", backends["tesseract"]["detail"])
        self.assertIn("tesseract-langpack-jpn", backends["tesseract"]["detail"])

        cfg_with_key = AppConfig(llm_api_key="sk-live", llm_base_url="https://api.openai.com/v1")
        backends_key = {b["id"]: b for b in detect_available_backends(cfg_with_key)}
        self.assertTrue(backends_key["vision_llm"]["available"])

    @mock.patch("hiroba.ocr.backends.subprocess.run")
    @mock.patch("hiroba.ocr.backends._get_tesseract_langs", return_value=["eng", "jpn"])
    @mock.patch("hiroba.ocr.backends.shutil.which", return_value="/usr/bin/tesseract")
    def test_run_ocr_tesseract_filters_missing_langs(
        self,
        _mock_which: mock.Mock,
        _mock_langs: mock.Mock,
        mock_run: mock.Mock,
    ) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            args=["tesseract"], returncode=0, stdout="日本語テスト\n", stderr=""
        )
        cfg = AppConfig(ocr_backend="tesseract", ocr_tesseract_lang="jpn+jpn_vert+eng")
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "sample.png"
            img_path.write_bytes(_make_png_bytes())

            res = run_ocr(img_path, cfg, backend="tesseract")
            self.assertIsNone(res.error)
            self.assertEqual(res.backend, "tesseract")
            self.assertEqual(res.text, "日本語テスト")

            called_cmd = mock_run.call_args.args[0]
            self.assertIn("-l", called_cmd)
            self.assertEqual(called_cmd[called_cmd.index("-l") + 1], "jpn+eng")

    def test_run_ocr_auto_prefers_vision_llm_over_tesseract_when_configured(self) -> None:
        cfg = AppConfig(ocr_backend="auto", llm_api_key="sk-abc")
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "shot.png"
            img_path.write_bytes(_make_png_bytes())

            with mock.patch("hiroba.ocr.backends.get_ocr_sidecar_python", return_value=None):
                with mock.patch("hiroba.ocr.backends._sidecar_installed_modules", return_value=set()):
                    with mock.patch("hiroba.ocr.backends.importlib.util.find_spec", return_value=None):
                        with mock.patch("hiroba.ocr.backends.LLMClient.ocr_image", return_value="東京"):
                            res = run_ocr(img_path, cfg)

        self.assertEqual(res.backend, "vision_llm")
        self.assertEqual(res.text, "東京")
        self.assertIsNone(res.error)

    def test_run_ocr_respects_custom_order_disable_and_fallback(self) -> None:
        from hiroba.models import OCRResult

        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "shot.png"
            img_path.write_bytes(_make_png_bytes())

            # 1) User disables vision_llm -> tesseract runs directly
            cfg_disabled = AppConfig(
                llm_api_key="sk-abc",
                ocr_backend_order=["vision_llm", "tesseract", "manga_ocr", "rapidocr"],
                ocr_enabled_backends=["tesseract"],
            )
            with mock.patch("hiroba.ocr.backends.get_ocr_sidecar_python", return_value=None):
                with mock.patch("hiroba.ocr.backends._sidecar_installed_modules", return_value=set()):
                    with mock.patch("hiroba.ocr.backends.importlib.util.find_spec", return_value=None):
                        with mock.patch(
                            "hiroba.ocr.backends._run_tesseract",
                            return_value=OCRResult(text="中国人", image_path=str(img_path), backend="tesseract"),
                        ) as mock_tess:
                            with mock.patch("hiroba.ocr.backends.LLMClient.ocr_image") as mock_llm:
                                res = run_ocr(img_path, cfg_disabled)
            self.assertEqual(res.backend, "tesseract")
            self.assertEqual(res.text, "中国人")
            mock_tess.assert_called_once()
            mock_llm.assert_not_called()

            # 2) User puts vision_llm above tesseract; vision_llm fails -> automatically falls back to tesseract
            cfg_fallback = AppConfig(
                llm_api_key="sk-abc",
                ocr_backend_order=["vision_llm", "tesseract", "manga_ocr", "rapidocr"],
                ocr_enabled_backends=["vision_llm", "tesseract"],
            )
            with mock.patch("hiroba.ocr.backends.get_ocr_sidecar_python", return_value=None):
                with mock.patch("hiroba.ocr.backends._sidecar_installed_modules", return_value=set()):
                    with mock.patch("hiroba.ocr.backends.importlib.util.find_spec", return_value=None):
                        with mock.patch(
                            "hiroba.ocr.backends.LLMClient.ocr_image",
                            side_effect=RuntimeError("model does not support vision"),
                        ):
                            with mock.patch(
                                "hiroba.ocr.backends._run_tesseract",
                                return_value=OCRResult(text="中国人", image_path=str(img_path), backend="tesseract"),
                            ):
                                res2 = run_ocr(img_path, cfg_fallback)
            self.assertEqual(res2.backend, "tesseract")
            self.assertEqual(res2.text, "中国人")
            self.assertIsNone(res2.error)

    def test_run_ocr_missing_file_returns_error(self) -> None:
        res = run_ocr("/nonexistent/path/image.png", AppConfig(), backend="tesseract")
        self.assertEqual(res.text, "")
        self.assertIsNotNone(res.error)

    @mock.patch("hiroba.ocr.screenshot.subprocess.run")
    @mock.patch("hiroba.ocr.screenshot.shutil.which")
    def test_get_clipboard_image_wayland(self, mock_which: mock.Mock, mock_run: mock.Mock) -> None:
        mock_which.side_effect = lambda cmd: "/usr/bin/wl-paste" if cmd == "wl-paste" else None
        mock_run.return_value = subprocess.CompletedProcess(
            args=["wl-paste"], returncode=0, stdout=_make_png_bytes((32, 32)), stderr=b""
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "clip.png"
            with mock.patch.dict("os.environ", {"XDG_SESSION_TYPE": "wayland"}):
                saved = get_clipboard_image(out)
            self.assertEqual(saved, out)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 0)

    def test_capture_area_screenshot_falls_back_from_portal_to_grim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cap.png"

            def fake_grim(target: Path) -> Path:
                target.write_bytes(_make_png_bytes((20, 20)))
                return target

            with mock.patch(
                "hiroba.ocr.screenshot._capture_via_portal",
                side_effect=ScreenshotError("portal unavailable"),
            ):
                with mock.patch(
                    "hiroba.ocr.screenshot.shutil.which",
                    side_effect=lambda name: f"/usr/bin/{name}" if name in {"grim", "slurp"} else None,
                ):
                    with mock.patch("hiroba.ocr.screenshot._capture_via_grim_slurp", side_effect=fake_grim):
                        result = capture_area_screenshot(out)
            self.assertEqual(result, out)
            self.assertTrue(out.is_file())

    def test_capture_area_screenshot_does_not_fallback_on_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cap.png"
            with mock.patch(
                "hiroba.ocr.screenshot._capture_via_portal",
                side_effect=_UserCancelledError("cancelled"),
            ):
                with mock.patch("hiroba.ocr.screenshot._capture_via_grim_slurp") as mock_grim:
                    with self.assertRaises(ScreenshotError):
                        capture_area_screenshot(out)
                    mock_grim.assert_not_called()


class TestAudioService(unittest.TestCase):
    @mock.patch("hiroba.audio.service.requests.post")
    @mock.patch("hiroba.audio.service.requests.get")
    def test_auto_cascade_skips_jpod_placeholder_and_falls_back_to_google_tts(
        self,
        mock_get: mock.Mock,
        mock_post: mock.Mock,
    ) -> None:
        # 1. JPod101 returns the 52,288-byte invalid placeholder
        # 2. VOICEVOX is not running (ConnectionError)
        # 3. Google TTS returns valid MP3 bytes
        mock_get.side_effect = [
            _mock_response(
                status_code=200,
                content=b"\x00" * 52288,
                headers={"Content-Type": "audio/mpeg"},
            ),
            _mock_response(
                status_code=200,
                content=b"ID3" + b"\x11" * 2048,
                headers={"Content-Type": "audio/mpeg"},
            ),
        ]
        mock_post.side_effect = requests.ConnectionError("voicevox offline")

        service = AudioService(AppConfig(audio_source="auto"))
        with tempfile.TemporaryDirectory() as tmp:
            path = service.fetch_audio("中国人", reading="ちゅうごくじん", output_dir=Path(tmp))
            self.assertTrue(path.is_file())
            self.assertIn("google_tts", path.name)
            self.assertEqual(path.suffix, ".mp3")

    @mock.patch("hiroba.audio.service.requests.post")
    def test_voicevox_two_step_synthesis(self, mock_post: mock.Mock) -> None:
        mock_post.side_effect = [
            _mock_response(status_code=200, json_data={"accent_phrases": [], "speedScale": 1.0}),
            _mock_response(status_code=200, content=b"RIFF" + b"\x00" * 512),
        ]
        cfg = AppConfig(audio_source="voicevox", voicevox_url="http://127.0.0.1:50021", voicevox_speaker=3)
        service = AudioService(cfg)
        with tempfile.TemporaryDirectory() as tmp:
            wav_path = service.fetch_audio("食べる", output_dir=Path(tmp))
            self.assertTrue(wav_path.is_file())
            self.assertEqual(wav_path.suffix, ".wav")
            self.assertTrue(wav_path.read_bytes().startswith(b"RIFF"))
            self.assertEqual(mock_post.call_count, 2)

    def test_audio_source_none_raises(self) -> None:
        service = AudioService(AppConfig(audio_source="none"))
        with self.assertRaises(AudioError):
            service.fetch_audio("猫")

    @mock.patch("hiroba.audio.service.subprocess.Popen")
    @mock.patch("hiroba.audio.service.shutil.which")
    def test_play_audio_invokes_mpv(self, mock_which: mock.Mock, mock_popen: mock.Mock) -> None:
        mock_which.side_effect = lambda name: "/usr/bin/mpv" if name == "mpv" else None
        service = AudioService(AppConfig())
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "test.mp3"
            clip.write_bytes(b"ID3DATA")
            service.play_audio(clip)
            cmd = mock_popen.call_args.args[0]
            self.assertEqual(cmd[:3], ["/usr/bin/mpv", "--no-video", "--really-quiet"])
            self.assertIn("--", cmd)
            self.assertEqual(cmd[-1], str(clip))

    @mock.patch("hiroba.audio.service.subprocess.Popen")
    @mock.patch("hiroba.audio.service.shutil.which")
    def test_start_and_stop_recording(self, mock_which: mock.Mock, mock_popen: mock.Mock) -> None:
        mock_which.side_effect = lambda name: "/usr/bin/pw-record" if name == "pw-record" else None

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mic.wav"
            fake_proc = mock.Mock()
            fake_proc.poll.return_value = None

            def fake_wait(timeout: float = 5.0) -> int:
                target.write_bytes(b"RIFF1234WAVEfmt ")
                fake_proc.poll.return_value = 0
                return 0

            fake_proc.wait.side_effect = fake_wait
            mock_popen.return_value = fake_proc

            service = AudioService(AppConfig())
            session = service.start_recording(target)
            self.assertIsInstance(session, RecordingSession)
            self.assertTrue(session.is_recording)
            out = session.stop()
            self.assertEqual(out, target)
            self.assertFalse(session.is_recording)


class TestBridgeServer(unittest.TestCase):
    def setUp(self) -> None:
        self.captured: list[CapturePayload] = []
        self.quick_added: list[CapturePayload] = []
        self.lookup_queries: list[str] = []

        def fake_lookup(query: str) -> LookupResult:
            self.lookup_queries.append(query)
            return LookupResult(
                query=query,
                suggested_reading="ちゅうごくじん",
                suggested_furigana="中国人[ちゅうごくじん]",
                is_compound_fallback=True,
                exact_entries=[
                    TermEntry(
                        expression="中国人",
                        reading="ちゅうごくじん",
                        dictionary="JMdict",
                        glossary_text=["Chinese person"],
                    )
                ],
                components=[
                    CompoundComponent(text="中国", reading="ちゅうごく", furigana="中国[ちゅうごく]", summary="China"),
                    CompoundComponent(text="人", reading="じん", furigana="人[じん]", summary="person"),
                ],
            )

        def fake_capture(payload: CapturePayload) -> None:
            self.captured.append(payload)

        def fake_quick_add(payload: CapturePayload) -> dict[str, object]:
            self.quick_added.append(payload)
            return {"ok": True, "note_id": 424242}

        self.server = BridgeServer(
            host="127.0.0.1",
            port=0,
            lookup_fn=fake_lookup,
            on_capture=fake_capture,
            on_quick_add=fake_quick_add,
        )
        self.server.start()
        self.base_url = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self) -> None:
        self.server.stop()

    def test_health_and_cors_preflight(self) -> None:
        self.assertTrue(self.server.is_running)

        ext_origin = "chrome-extension://abcdefghijklmnop"
        r = requests.get(
            f"{self.base_url}/api/health",
            headers={"Origin": ext_origin},
            timeout=3,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), ext_origin)
        self.assertIsNone(r.headers.get("Access-Control-Allow-Private-Network"))
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["app"], "hiroba")
        self.assertEqual(data["version"], "0.2.0")

        opt = requests.options(
            f"{self.base_url}/api/capture",
            headers={"Origin": ext_origin},
            timeout=3,
        )
        self.assertEqual(opt.status_code, 204)
        self.assertEqual(opt.headers.get("Access-Control-Allow-Origin"), ext_origin)
        self.assertIn("POST", opt.headers.get("Access-Control-Allow-Methods", ""))

        # External web origins must be rejected with 403
        evil = requests.post(
            f"{self.base_url}/api/capture",
            headers={"Origin": "https://evil.example"},
            json={"expression": "test"},
            timeout=3,
        )
        self.assertEqual(evil.status_code, 403)
        self.assertIsNone(evil.headers.get("Access-Control-Allow-Origin"))

        # Optional token enforcement
        self.server.auth_token = "secret-token-123"
        try:
            unauth = requests.post(
                f"{self.base_url}/api/capture",
                json={"expression": "test"},
                timeout=3,
            )
            self.assertEqual(unauth.status_code, 401)
            authed = requests.post(
                f"{self.base_url}/api/capture",
                headers={"X-Hiroba-Token": "secret-token-123"},
                json={"expression": "test"},
                timeout=3,
            )
            self.assertEqual(authed.status_code, 200)
        finally:
            self.server.auth_token = ""

    def test_lookup_get_and_post_with_offset(self) -> None:
        r_get = requests.get(f"{self.base_url}/api/lookup", params={"text": "中国人"}, timeout=3)
        self.assertEqual(r_get.status_code, 200)
        body = r_get.json()
        self.assertEqual(body["query"], "中国人")
        self.assertEqual(body["suggested_reading"], "ちゅうごくじん")
        self.assertEqual(len(body["components"]), 2)

        r_post = requests.post(
            f"{self.base_url}/api/lookup",
            json={"text": "私は中国人です。", "offset": 2},
            timeout=3,
        )
        self.assertEqual(r_post.status_code, 200)
        self.assertEqual(r_post.json()["query"], "中国人です。")
        self.assertEqual(self.lookup_queries[-1], "中国人です。")

    def test_capture_and_quick_add_round_trip(self) -> None:
        payload = {
            "expression": "中国人",
            "sentence": "私は中国人です。",
            "reading": "ちゅうごくじん",
            "definition": "Chinese person",
            "url": "https://example.jp/article",
            "title": "Example Page",
            "is_sentence": False,
        }
        r = requests.post(f"{self.base_url}/api/capture", json=payload, timeout=3)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"ok": True})
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(self.captured[0].expression, "中国人")
        self.assertEqual(self.captured[0].url, "https://example.jp/article")

        r_qa = requests.post(f"{self.base_url}/api/quick-add", json=payload, timeout=3)
        self.assertEqual(r_qa.status_code, 200)
        self.assertEqual(r_qa.json(), {"ok": True, "note_id": 424242})
        self.assertEqual(len(self.quick_added), 1)

    def test_error_responses(self) -> None:
        r_bad = requests.post(f"{self.base_url}/api/capture", json={"sentence": ""}, timeout=3)
        self.assertEqual(r_bad.status_code, 400)
        self.assertFalse(r_bad.json()["ok"])

        r_not_found = requests.get(f"{self.base_url}/api/unknown", timeout=3)
        self.assertEqual(r_not_found.status_code, 404)


class NewFeaturesTest(unittest.TestCase):
    def test_backfill_pitch_and_audio_covers_ja_and_en(self) -> None:
        from hiroba.ui.services import backfill_hiroba_pitch_and_audio

        with tempfile.TemporaryDirectory() as tmp:
            ja_mp3 = Path(tmp) / "ja.mp3"
            en_mp3 = Path(tmp) / "en.mp3"
            ja_mp3.write_bytes(b"ID3-ja-audio")
            en_mp3.write_bytes(b"ID3-en-audio")

            class FakeAnki:
                def __init__(self) -> None:
                    self.updated: list[tuple[int, dict[str, str], str | None]] = []
                    self.uploaded: list[Path] = []

                def find_notes(self, query: str) -> list[int]:
                    if '"Lapis"' in query:
                        return [101, 102]
                    if '"Hiroba English"' in query:
                        return [201]
                    return []

                def notes_info(self, note_ids: list[int]) -> list[dict]:
                    data = {
                        101: {
                            "noteId": 101,
                            "modelName": "Lapis",
                            "fields": {
                                "Expression": {"value": "食べる"},
                                "ExpressionReading": {"value": "たべる"},
                                "PitchPosition": {"value": ""},
                                "ExpressionAudio": {"value": ""},
                                "IsSentenceCard": {"value": ""},
                            },
                        },
                        102: {
                            "noteId": 102,
                            "modelName": "Lapis",
                            "fields": {
                                "Expression": {"value": "今日は晴れです。"},
                                "PitchPosition": {"value": ""},
                                "ExpressionAudio": {"value": ""},
                                "IsSentenceCard": {"value": "1"},
                            },
                        },
                        201: {
                            "noteId": 201,
                            "modelName": "Hiroba English",
                            "fields": {
                                "Word": {"value": "pretend"},
                                "WordAudio": {"value": ""},
                                "IsSentenceCard": {"value": ""},
                            },
                        },
                    }
                    return [data[nid] for nid in note_ids if nid in data]

                def store_media_file_from_path(self, path: Path) -> str:
                    self.uploaded.append(Path(path))
                    return Path(path).name

                def update_note_fields(self, nid: int, fields: dict[str, str], model_name: str | None = None) -> None:
                    self.updated.append((nid, dict(fields), model_name))

            class FakeLLM:
                def analyze_pitch(self, expr: str, **_kw):
                    return ("[2]", True)

            class FakeAudio:
                def fetch_audio_with_source(self, expr: str, reading: str = "", lang: str = "ja"):
                    return (en_mp3, "en_dict") if lang == "en" else (ja_mp3, "jpod101")

            anki = FakeAnki()
            stats = backfill_hiroba_pitch_and_audio(
                anki=anki,
                llm=FakeLLM(),
                audio_service=FakeAudio(),
                model_names=("Lapis", "Hiroba English"),
            )
            self.assertEqual(stats["total"], 2)
            self.assertEqual(stats["updated"], 2)
            self.assertEqual(stats["pitch_updated"], 1)
            self.assertEqual(stats["audio_updated"], 2)
            self.assertEqual(stats["failed"], 0)
            by_id = {nid: flds for nid, flds, _m in anki.updated}
            self.assertIn("PitchPosition", by_id[101])
            self.assertEqual(by_id[101]["ExpressionAudio"], "[sound:ja.mp3]")
            self.assertEqual(by_id[201], {"WordAudio": "[sound:en.mp3]"})

    def test_tesseract_prepare_does_not_over_upscale_large_word_crop(self) -> None:
        from PIL import Image
        from hiroba.ocr.backends import (
            _looks_like_cjk_misread_as_ascii,
            _prepare_tesseract_image,
        )

        self.assertTrue(_looks_like_cjk_misread_as_ascii("fee Fe] A."))
        self.assertTrue(_looks_like_cjk_misread_as_ascii("wee Le] A"))
        self.assertFalse(_looks_like_cjk_misread_as_ascii("韓国人"))
        self.assertFalse(_looks_like_cjk_misread_as_ascii("Annie loved pretend thing."))

        with tempfile.TemporaryDirectory() as tmp:
            # 276x130 word crop (like 韓国人): must NOT be 2x upscaled; only padded by 16px border
            large_path = Path(tmp) / "large.png"
            Image.new("RGB", (276, 130), (245, 245, 245)).save(large_path)
            eff_path, is_vert, cleanup = _prepare_tesseract_image(large_path)
            try:
                self.assertFalse(is_vert)
                with Image.open(eff_path) as out_im:
                    self.assertEqual(out_im.size, (276 + 32, 130 + 32))
            finally:
                if cleanup is not None:
                    cleanup.unlink(missing_ok=True)

            # Tiny 80x28 crop: should be upscaled 3x + 16px border
            tiny_path = Path(tmp) / "tiny.png"
            Image.new("RGB", (80, 28), (255, 255, 255)).save(tiny_path)
            eff_tiny, _v, cleanup_tiny = _prepare_tesseract_image(tiny_path)
            try:
                with Image.open(eff_tiny) as out_tiny:
                    self.assertEqual(out_tiny.size, (80 * 3 + 32, 28 * 3 + 32))
            finally:
                if cleanup_tiny is not None:
                    cleanup_tiny.unlink(missing_ok=True)

    @mock.patch("hiroba.ocr.backends._get_tesseract_langs", return_value=["eng", "script/Japanese"])
    @mock.patch("hiroba.ocr.backends.shutil.which", return_value="/usr/bin/tesseract")
    @mock.patch("hiroba.ocr.backends.subprocess.run")
    def test_tesseract_retries_jpn_only_on_ascii_gibberish(
        self,
        mock_run: mock.Mock,
        _mock_which: mock.Mock,
        _mock_langs: mock.Mock,
    ) -> None:
        mock_run.side_effect = [
            subprocess.CompletedProcess(args=["tesseract"], returncode=0, stdout="fee Fe] A.\n", stderr=""),
            subprocess.CompletedProcess(args=["tesseract"], returncode=0, stdout="韓国 人\n", stderr=""),
        ]
        cfg = AppConfig(ocr_backend="tesseract", ocr_tesseract_lang="jpn+eng")
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "word.png"
            img_path.write_bytes(_make_png_bytes((276, 130)))
            res = run_ocr(img_path, cfg, backend="tesseract")
            self.assertEqual(res.text, "韓国人")
            self.assertEqual(mock_run.call_count, 2)
            self.assertEqual(mock_run.call_args_list[1].args[0][4], "script/Japanese")

    def test_classify_duplicate_notes_distinguishes_pos_and_reading(self) -> None:
        from hiroba.anki.client import classify_duplicate_notes, normalize_pos_tokens

        self.assertEqual(normalize_pos_tokens("adj. · v."), {"adjective", "verb"})
        infos_en = [
            {"noteId": 10, "fields": {"Word": {"value": "pretend"}, "PartOfSpeech": {"value": "verb"}}}
        ]
        # Different POS (adjective vs existing verb) -> auto-allow duplicate
        res_diff = classify_duplicate_notes([10], infos_en, current_pos="adjective")
        self.assertTrue(res_diff["allow_auto_duplicate"])
        self.assertEqual(res_diff["conflict_ids"], [])
        self.assertEqual(res_diff["other_pos"], ["verb"])

        # Same POS (verb vs existing verb) -> true conflict
        res_same = classify_duplicate_notes([10], infos_en, current_pos="v.")
        self.assertFalse(res_same["allow_auto_duplicate"])
        self.assertEqual(res_same["conflict_ids"], [10])

        # Japanese homograph different reading -> auto-allow duplicate
        infos_ja = [
            {"noteId": 20, "fields": {"Expression": {"value": "風"}, "ExpressionReading": {"value": "かぜ"}}}
        ]
        res_ja = classify_duplicate_notes([20], infos_ja, current_reading="ふう")
        self.assertTrue(res_ja["allow_auto_duplicate"])
        self.assertEqual(res_ja["other_readings"], ["かぜ"])

    def test_setup_deps_inspect_environment(self) -> None:
        from hiroba.setup_deps import find_compatible_ocr_python, inspect_environment

        info = inspect_environment()
        self.assertIn("python", info)
        self.assertIn("core", info)
        self.assertIn("python_optional", info)
        self.assertIn("system_tools", info)
        # On systems with python3.11-3.13 installed, find_compatible_ocr_python returns a valid path
        compat = find_compatible_ocr_python()
        if compat is not None:
            self.assertTrue(Path(compat).is_file())

    def test_sidecar_ocr_detection_and_dispatch(self) -> None:
        from hiroba.ocr import backends as ob

        with mock.patch.object(ob, "_sidecar_installed_modules", return_value={"rapidocr_onnxruntime", "manga_ocr"}):
            with mock.patch("hiroba.ocr.backends.importlib.util.find_spec", return_value=None):
                detected = {b["id"]: b for b in ob.detect_available_backends(AppConfig())}
                self.assertTrue(detected["rapidocr"]["available"])
                self.assertTrue(detected["manga_ocr"]["available"])
                self.assertIn("isolated OCR venv", detected["rapidocr"]["detail"])

    def test_pos_multiword_non_collision_auxiliary_verb_vs_verb(self) -> None:
        from hiroba.anki.client import classify_duplicate_notes, normalize_pos_tokens

        self.assertEqual(normalize_pos_tokens("auxiliary verb"), {"auxiliary verb"})
        self.assertEqual(normalize_pos_tokens("modal verb"), {"modal verb"})
        self.assertEqual(normalize_pos_tokens("phrasal verb"), {"phrasal verb"})
        self.assertEqual(normalize_pos_tokens("verb"), {"verb"})
        self.assertTrue(
            normalize_pos_tokens("auxiliary verb").isdisjoint(normalize_pos_tokens("verb"))
        )

        infos = [
            {"noteId": 77, "fields": {"Word": {"value": "have"}, "PartOfSpeech": {"value": "auxiliary verb"}}}
        ]
        res = classify_duplicate_notes([77], infos, current_pos="verb")
        self.assertTrue(res["allow_auto_duplicate"])
        self.assertEqual(res["conflict_ids"], [])
        self.assertEqual(res["other_pos"], ["auxiliary verb"])

    @mock.patch("hiroba.llm.client.requests.post")
    def test_llm_retry_after_header_honored_in_sleeper_and_logs(self, mock_post: mock.Mock) -> None:
        sleeps: list[float] = []
        mock_post.side_effect = [
            _mock_response(status_code=429, text="Too Many Requests", headers={"Retry-After": "5"}),
            _mock_response(
                json_data={
                    "choices": [{"message": {"content": '{"pitch_hint": "1", "is_verb_or_adj": false}'}}]
                }
            ),
        ]
        cfg = AppConfig(
            llm_base_url="https://api.example.com/v1",
            llm_api_key="sk-test",
            llm_model="gpt-4o-mini",
        )
        with LLMClient(cfg) as client:
            with self.assertLogs("hiroba.llm.client", level="WARNING") as cm:
                hint, is_va = client.analyze_pitch("雨", reading="あめ", sleep_fn=sleeps.append)
        self.assertEqual(hint, "1")
        self.assertFalse(is_va)
        self.assertEqual(sleeps, [5.0])
        self.assertTrue(any("5.0s" in msg for msg in cm.output))

    @mock.patch("hiroba.audio.service.requests.get")
    def test_audio_english_dict_blocks_ssrf_redirect(self, mock_get: mock.Mock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = AudioService(AppConfig())

            def fake_get(url: str, **kwargs: object) -> mock.Mock:
                if "dictionaryapi.dev" in url:
                    return _mock_response(
                        json_data=[
                            {"phonetics": [{"audio": "https://cdn.example.com/word-us.mp3"}]}
                        ]
                    )
                if url == "https://cdn.example.com/word-us.mp3":
                    self.assertIs(kwargs.get("allow_redirects"), False)
                    return _mock_response(
                        status_code=302,
                        headers={"Location": "http://127.0.0.1:8080/internal-secret.mp3"},
                    )
                raise AssertionError(f"SSRF redirect was followed to unsafe URL: {url}")

            mock_get.side_effect = fake_get
            with self.assertRaises(AudioError) as ctx:
                svc._fetch_english_dict_audio("wooden", "", Path(tmp))
            self.assertIn("Blocked unsafe English audio URL", str(ctx.exception))
            svc.close()

    def test_sidecar_readline_buffered_lines_and_partial_line_timeout(self) -> None:
        import os

        from hiroba.ocr.backends import _SidecarOCRProcess

        proc = _SidecarOCRProcess(Path("/usr/bin/python3"), "rapidocr", timeout=0.08)
        r_fd, w_fd = os.pipe()
        try:
            with os.fdopen(r_fd, "r", encoding="utf-8", buffering=1) as reader:
                # 1) Two JSON lines arriving in a single OS write must BOTH read without false timeout
                os.write(w_fd, b'{"text":"first"}\n{"text":"second"}\n')
                ok1, line1 = proc._readline_with_timeout(reader, 0.2)
                ok2, line2 = proc._readline_with_timeout(reader, 0.2)
                self.assertTrue(ok1)
                self.assertTrue(ok2)
                self.assertEqual(line1.strip(), '{"text":"first"}')
                self.assertEqual(line2.strip(), '{"text":"second"}')

                # 2) Partial line without newline must time out cleanly instead of hanging forever
                os.write(w_fd, b'{"text":"partial-no-newline"')
                ok3, line3 = proc._readline_with_timeout(reader, 0.08)
                self.assertFalse(ok3)
                self.assertEqual(line3, "")
        finally:
            os.close(w_fd)

    def test_bridge_forwards_sentence_tagger_flag_and_health_auth_required(self) -> None:
        seen_calls: list[tuple[str, str]] = []
        tagger_flags: list[bool] = []

        def fake_lookup(query: str, sentence: str = "") -> LookupResult:
            seen_calls.append((query, sentence))
            return LookupResult(
                query=query,
                exact_entries=[
                    TermEntry(
                        expression="pretend",
                        reading="/prɪˈtend/",
                        dictionary="OALDPE",
                        glossary_html=(
                            '<div class="entry"><span class="pos">verb</span>'
                            '<span class="def">to act falsely</span></div>'
                            '<div class="entry"><span class="pos">adjective</span>'
                            '<span class="def">not real</span></div>'
                        ),
                        glossary_text=["pretend"],
                    )
                ],
            )

        def fake_summarize(entry: TermEntry, *, sentence: str = "", use_external_tagger: bool = True, **_kw):
            tagger_flags.append(use_external_tagger)
            return "not real"

        bridge = BridgeServer(
            host="127.0.0.1",
            port=0,
            lookup_fn=fake_lookup,
            auth_token="tok-xyz",
            use_english_pos_tagger_fn=lambda: False,
        )
        bridge.start()
        try:
            base = f"http://127.0.0.1:{bridge.port}"
            health = requests.get(f"{base}/api/health", timeout=3).json()
            self.assertTrue(health["ok"])
            self.assertTrue(health["auth_required"])

            with mock.patch("hiroba.formatting.summarize_entry_text", side_effect=fake_summarize):
                resp = requests.post(
                    f"{base}/api/lookup",
                    headers={"X-Hiroba-Token": "tok-xyz"},
                    json={"text": "pretend", "sentence": "Annie loved pretend thing."},
                    timeout=3,
                )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(seen_calls, [("pretend", "Annie loved pretend thing.")])
            self.assertTrue(tagger_flags)
            self.assertTrue(all(flag is False for flag in tagger_flags))

            bridge.auth_token = ""
            health_open = requests.get(f"{base}/api/health", timeout=3).json()
            self.assertFalse(health_open["auth_required"])
        finally:
            bridge.stop()

    def test_clipboard_text_isolates_wl_paste_timeout_and_falls_back_to_xclip(self) -> None:
        from hiroba.ocr.screenshot import get_clipboard_text

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "wl-paste" in cmd[0]:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=3)
            return subprocess.CompletedProcess(cmd, 0, stdout="fallback text".encode("utf-8"), stderr=b"")

        with mock.patch.dict("os.environ", {"WAYLAND_DISPLAY": "wayland-0"}):
            with mock.patch(
                "hiroba.ocr.screenshot.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}" if name in ("wl-paste", "xclip") else None,
            ):
                with mock.patch("hiroba.ocr.screenshot.subprocess.run", side_effect=fake_run):
                    self.assertEqual(get_clipboard_text(), "fallback text")


if __name__ == "__main__":
    unittest.main()
