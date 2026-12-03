"""Browser capture, LLM analysis, OCR, and clipboard text capture actions for Hiroba MainWindow."""

from __future__ import annotations

import logging
from copy import deepcopy

from hiroba.models import (
    CapturePayload,
    CardType,
    LLMAnalysisResult,
    OCRResult,
)
from hiroba.ui.main.helpers import _get_text, _set_text
from hiroba.ui.services import safe_parse_pitch_hint

logger = logging.getLogger(__name__)


class MainWindowCaptureActionsMixin:
    """Browser capture payloads, LLM analysis, screenshot/clipboard OCR, and clipboard text triggers."""

    def apply_capture_payload(
        self, payload: CapturePayload, auto_lookup: bool = True
    ) -> None:
        """Populate form fields from a browser extension /api/capture payload."""
        expr = (payload.expression or "").strip()
        req_ct = (payload.card_type or "").strip().lower()
        sent = "" if req_ct == "vocab" else (payload.sentence or "").strip()

        misc_parts = [p for p in (payload.title.strip(), payload.url.strip()) if p]
        if misc_parts:
            self.misc_info_entry.set_text(" · ".join(misc_parts))

        if expr or sent:
            self._auto_switch_language(expr or sent)

        # Pure sentence capture (no separate target word) -> stage into Sentence + Token Chips
        if (payload.is_sentence or req_ct == "sentence") and (not expr or expr == sent):
            target_sent = sent or expr
            self.stage_sentence(target_sent, auto_card_type=True, clear_expression=True)
            self.show_toast(f"已捕获句子: {target_sent[:20]}")
            return

        if expr:
            self.expression_entry.set_text(expr)
        if payload.reading:
            self._set_reading_programmatic(payload.reading.strip(), auto=False)
        if payload.definition:
            _set_text(self.main_def_view, payload.definition.strip())
        else:
            _set_text(self.main_def_view, "")

        if sent:
            self._set_sentence_programmatic(sent)
            self.refresh_sentence_tokens(sent)
            self._sync_sentence_furigana(sent)
            if expr and req_ct in ("word_and_sentence", "click"):
                self.highlight_expression_in_sentence()
        else:
            self._set_sentence_programmatic("")
            self.sentence_furigana_entry.set_text("")
            self.refresh_sentence_tokens("")

        if req_ct:
            try:
                self.set_card_type(CardType(req_ct))
            except ValueError:
                pass
        elif payload.is_sentence:
            self.set_card_type(CardType.SENTENCE)
        elif sent and expr and self.get_card_type() in (CardType.VOCAB, CardType.SENTENCE):
            self.set_card_type(self._preferred_context_card_type())

        if auto_lookup and expr and self.services.lookup_engine is not None:
            self.trigger_lookup(
                auto_fill_if_empty=not bool(payload.definition),
                allow_sentence_redirect=not bool(sent),
            )
        elif expr or payload.reading:
            self._maybe_auto_fetch_audio()

        self.show_toast(f"已捕获: {expr[:24]}")

    def apply_llm_result(self, result: LLMAnalysisResult) -> None:
        """Apply structured output from LLMClient.analyze_expression."""
        if result.reading:
            self._set_reading_programmatic(result.reading.strip(), auto=False)
        if self._language_mode == "en":
            if getattr(result, "part_of_speech", ""):
                self.pos_entry.set_text(result.part_of_speech.strip())
        else:
            if result.furigana:
                self._set_furigana_programmatic(result.furigana.strip(), manual=False)
            elif result.reading:
                self._sync_auto_furigana()

        if result.main_definition:
            _set_text(self.main_def_view, result.main_definition.strip())

        if result.glossary_html:
            _set_text(self.glossary_view, result.glossary_html.strip())

        if self._language_mode == "ja" and result.sentence_furigana:
            self.sentence_furigana_entry.set_text(result.sentence_furigana.strip())

        if result.sentence_translation:
            if self._language_mode == "en":
                self.sentence_translation_entry.set_text(result.sentence_translation.strip())
            else:
                # Append sentence translation nicely into MainDefinition if not already included
                cur_def = _get_text(self.main_def_view).strip()
                if result.sentence_translation.strip() not in cur_def:
                    combined = (
                        f"{cur_def}\n例句翻译：{result.sentence_translation.strip()}"
                        if cur_def
                        else result.sentence_translation.strip()
                    )
                    _set_text(self.main_def_view, combined)

        if result.pitch_hint and not self._pitch_position_html:
            llm_reading = result.reading.strip() or self.reading_entry.get_text().strip()
            parsed_pitches = safe_parse_pitch_hint(
                result.pitch_hint,
                reading=llm_reading,
                source="AI",
                is_verb_or_adj=self._pitch_is_verb_or_adj,
            )
            if parsed_pitches:
                self._set_pitch_entries(
                    parsed_pitches,
                    llm_reading,
                    is_verb_or_adj=self._pitch_is_verb_or_adj,
                    update_entry=True,
                )
            elif not self.pitch_badge.get_visible():
                self.pitch_badge.set_text(result.pitch_hint.strip())
                self.pitch_badge.set_visible(True)

        if result.notes and not self.hint_entry.get_text().strip():
            self.hint_entry.set_text(result.notes.strip())

        self.show_toast("AI 分析完成")
        self._maybe_auto_fetch_audio(
            reading_override=result.reading.strip() or None,
            reset_source_order=True,
        )

    def apply_ocr_result(self, result: OCRResult) -> None:
        """Populate expression/sentence and picture preview from an OCRResult."""
        if result.image_path:
            self.set_picture_attachment(
                result.image_path,
                detail=f"OCR ({result.backend})",
            )

        text = (result.text or "").strip()
        if not text:
            self.show_toast(result.error or "OCR 未识别到文字")
            return

        if self._is_sentence_text(text):
            self.stage_sentence(
                text,
                auto_card_type=True,
                clear_expression=not bool(self.expression_entry.get_text().strip()),
            )
            self.show_toast(f"OCR 识别到句子 ({result.backend})：可点选下方词块设为词条")
        else:
            self.expression_entry.set_text(text)
            self.show_toast(f"OCR 识别: {text}")
            if self.services.lookup_engine is not None:
                self.trigger_lookup(auto_fill_if_empty=True, allow_sentence_redirect=False)

    def trigger_llm_analyze(self) -> None:
        expr = self.expression_entry.get_text().strip()
        sentence = _get_text(self.sentence_view).strip()
        if not expr and not sentence:
            self.show_toast("请先输入单词或例句")
            self.focus_expression()
            return
        llm = self.services.llm
        if llm is None:
            self.show_toast("未配置 LLM 客户端")
            return

        target_expr = expr or sentence
        reading_hint = self.reading_entry.get_text().strip()
        is_sentence = self.get_card_type() == CardType.SENTENCE or (not expr and bool(sentence))
        lang_snapshot = self._language_mode

        self._set_busy(True, "AI 正在分析...")

        def _work() -> LLMAnalysisResult:
            try:
                return llm.analyze_expression(
                    expression=target_expr,
                    sentence=sentence,
                    reading_hint=reading_hint,
                    is_sentence=is_sentence,
                    language=lang_snapshot,
                )
            except TypeError:
                return llm.analyze_expression(
                    expression=target_expr,
                    sentence=sentence,
                    reading_hint=reading_hint,
                    is_sentence=is_sentence,
                )

        def _ok(result: LLMAnalysisResult) -> None:
            self._set_busy(False)
            self.apply_llm_result(result)

        def _err(exc: Exception) -> None:
            self._set_busy(False, "AI 分析失败")
            self.show_toast(f"AI 分析失败: {exc}")

        self._tasks.submit(
            _work,
            _ok,
            _err,
            key="llm",
            on_discard=lambda: self._set_busy(False),
        )

    def trigger_screenshot_ocr(self) -> None:
        self._set_busy(True, "请选择截图区域...")
        cfg_snapshot = deepcopy(self.config)

        def _work() -> OCRResult:
            img_path = self.services.ocr_capture_fn()
            return self.services.ocr_run_fn(img_path, cfg_snapshot, None)

        def _ok(result: OCRResult) -> None:
            self._set_busy(False)
            self.apply_ocr_result(result)

        def _err(exc: Exception) -> None:
            self._set_busy(False, "截图 OCR 取消或失败")
            self.show_toast(f"截图 OCR 失败: {exc}")

        self._tasks.submit(
            _work,
            _ok,
            _err,
            key="ocr",
            on_discard=lambda: self._set_busy(False),
        )

    def trigger_clipboard_ocr(self) -> None:
        self._set_busy(True, "正在读取剪贴板图片...")
        cfg_snapshot = deepcopy(self.config)

        def _work() -> OCRResult | None:
            img_path = self.services.ocr_clipboard_fn()
            if img_path is None:
                return None
            return self.services.ocr_run_fn(img_path, cfg_snapshot, None)

        def _ok(result: OCRResult | None) -> None:
            self._set_busy(False)
            if result is None:
                self.show_toast("剪贴板中没有图片")
                return
            self.apply_ocr_result(result)

        def _err(exc: Exception) -> None:
            self._set_busy(False, "剪贴板 OCR 失败")
            self.show_toast(f"剪贴板 OCR 失败: {exc}")

        self._tasks.submit(
            _work,
            _ok,
            _err,
            key="ocr",
            on_discard=lambda: self._set_busy(False),
        )

    def trigger_clipboard_text_capture(self) -> None:
        """Read text from the system clipboard, populate Hiroba, and auto-lookup."""
        self._set_busy(True, "正在读取剪贴板文本...")

        def _work() -> str | None:
            return self.services.clipboard_text_fn()

        def _ok(text: str | None) -> None:
            self._set_busy(False)
            cleaned = (text or "").strip()
            if not cleaned:
                self.show_toast("剪贴板中没有文本")
                return
            if self._is_sentence_text(cleaned):
                self.stage_sentence(cleaned, auto_card_type=True, clear_expression=True)
                self.show_toast(f"已从剪贴板捕获句子: {cleaned[:18]}")
            else:
                payload = CapturePayload(
                    expression=cleaned,
                    sentence="",
                    is_sentence=False,
                )
                self.apply_capture_payload(payload, auto_lookup=True)
                self.show_toast(f"已从剪贴板取词: {cleaned[:18]}")

        def _err(exc: Exception) -> None:
            self._set_busy(False, "剪贴板取词失败")
            self.show_toast(f"剪贴板取词失败: {exc}")

        self._tasks.submit(
            _work,
            _ok,
            _err,
            key="clipboard_text",
            on_discard=lambda: self._set_busy(False),
        )
