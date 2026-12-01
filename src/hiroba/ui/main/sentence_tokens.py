"""Interactive sentence token chips, selection highlighting, and sentence furigana."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from hiroba.hotkeys import format_accel_human
from hiroba.models import (
    CapturePayload,
    CardType,
    LLMAnalysisResult,
    LapisNoteDraft,
    LookupResult,
    OCRResult,
    PitchAccentEntry,
    SentenceToken,
    apply_bold_span,
    strip_bold_tags,
)
from hiroba.ui.main.helpers import (
    CARD_TYPE_ITEMS,
    QUICK_AUDIO_SOURCES,
    _CONCRETE_AUDIO_SOURCE_IDS,
    _get_text,
    _set_text,
)
from hiroba.ui.services import (
    extract_local_mdx_audio,
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    safe_format_pitch_fields,
    safe_parse_pitch_hint,
    summarize_compound_result,
    summarize_entry_text,
)

logger = logging.getLogger(__name__)


class MainWindowSentenceTokensMixin:
    """Interactive sentence token chips, selection highlighting, and sentence furigana."""

    def _set_sentence_programmatic(self, text: str) -> None:
        self._updating_sentence = True
        try:
            _set_text(self.sentence_view, text)
        finally:
            self._updating_sentence = False

    def _on_sentence_changed(self, _buf: Gtk.TextBuffer) -> None:
        if self._updating_sentence:
            return
        self._schedule_sentence_tokens_refresh()

    def _on_sentence_selection_changed(self, buf: Gtk.TextBuffer, _pspec: Any) -> None:
        has_sel = bool(buf.get_has_selection())
        if has_sel:
            bounds = buf.get_selection_bounds()
            if bounds:
                sel_text = strip_bold_tags(buf.get_text(bounds[0], bounds[1], True)).strip()
                has_sel = bool(sel_text)
        self.selection_to_expr_btn.set_visible(has_sel)

    def _schedule_sentence_tokens_refresh(self) -> None:
        if self._sentence_token_timeout_id is not None:
            GLib.source_remove(self._sentence_token_timeout_id)
            self._sentence_token_timeout_id = None

        text = _get_text(self.sentence_view).strip()
        if not text:
            self._clear_sentence_tokens()
            return

        def _fire() -> bool:
            self._sentence_token_timeout_id = None
            self.refresh_sentence_tokens()
            return False

        self._sentence_token_timeout_id = GLib.timeout_add(200, _fire)

    def _clear_sentence_tokens(self) -> None:
        if self._sentence_token_timeout_id is not None:
            GLib.source_remove(self._sentence_token_timeout_id)
            self._sentence_token_timeout_id = None
        self._sentence_tokens = []
        self._token_buttons = []
        self._selected_token_range = None
        child = self.sentence_tokens_flow.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.sentence_tokens_flow.remove(child)
            child = nxt
        self.sentence_tokens_revealer.set_reveal_child(False)
        self.selection_to_expr_btn.set_visible(False)

    def _is_sentence_text(self, text: str) -> bool:
        cleaned = strip_bold_tags(text or "").strip()
        if not cleaned:
            return False
        engine = self.services.lookup_engine
        if engine is not None and hasattr(engine, "is_sentence"):
            try:
                return bool(engine.is_sentence(cleaned))
            except Exception:
                pass
        return (
            len(cleaned) >= 12
            or any(p in cleaned for p in ("。", "！", "？", "!", "?", "\n"))
            or ("、" in cleaned and len(cleaned) >= 6)
        )

    def _rerank_english_pos_for_current_sentence(self) -> None:
        """Re-rank POS display in English mode when sentence context changes after a lookup."""
        if self._language_mode != "en":
            return
        if self._last_lookup is None or not self._last_lookup.exact_entries:
            return
        expr = self.expression_entry.get_text().strip()
        if not expr:
            return
        sent = _get_text(self.sentence_view).strip()
        from hiroba.language import extract_english_pos_from_entries

        pos_val = extract_english_pos_from_entries(
            self._last_lookup.exact_entries,
            word=expr,
            sentence=sent,
            use_external_tagger=bool(self.config.use_english_pos_tagger),
        )
        if pos_val:
            self.pos_entry.set_text(pos_val)

    def _sync_sentence_furigana(self, sentence: str | None = None) -> None:
        if self._language_mode == "en":
            self.sentence_furigana_entry.set_text("")
            return
        raw = (sentence if sentence is not None else _get_text(self.sentence_view)).strip()
        if not raw:
            self.sentence_furigana_entry.set_text("")
            return
        engine = self.services.lookup_engine
        if engine is not None and hasattr(engine, "annotate_sentence_furigana"):
            try:
                annotated = engine.annotate_sentence_furigana(raw)
                if annotated:
                    self.sentence_furigana_entry.set_text(annotated)
            except Exception:
                pass

    def _is_shift_pressed(self) -> bool:
        try:
            display = self.get_display()
            if display is None:
                return False
            seat = display.get_default_seat()
            if seat is None:
                return False
            keyboard = seat.get_keyboard()
            if keyboard is None:
                return False
            return bool(keyboard.get_modifier_state() & Gdk.ModifierType.SHIFT_MASK)
        except Exception:
            return False

    def refresh_sentence_tokens(self, sentence: str | None = None) -> None:
        """Tokenize the current sentence and render interactive 1-click word chips."""
        raw = sentence if sentence is not None else _get_text(self.sentence_view)
        plain = strip_bold_tags(raw)
        if not plain.strip():
            self._clear_sentence_tokens()
            return

        tokens: list[SentenceToken] = []
        engine = self.services.lookup_engine
        if engine is not None and hasattr(engine, "analyze_sentence_tokens"):
            try:
                tokens = engine.analyze_sentence_tokens(plain)
            except Exception:
                tokens = []

        if not tokens:
            # Lightweight fallback when lookup_engine is None (e.g., standalone unit tests)
            tokens = [
                SentenceToken(
                    surface=plain.strip(),
                    base_form=plain.strip(),
                    reading="",
                    pos="",
                    start=0,
                    end=len(plain.strip()),
                    is_content_word=True,
                    is_punctuation=False,
                )
            ]

        self._clear_sentence_tokens()
        self._sentence_tokens = tokens
        self._token_buttons = [None] * len(tokens)

        for idx, tok in enumerate(tokens):
            if tok.is_punctuation:
                lbl = Gtk.Label(label=tok.surface)
                lbl.add_css_class("token-punct")
                lbl.set_valign(Gtk.Align.CENTER)
                self.sentence_tokens_flow.append(lbl)
                continue

            btn = Gtk.Button(label=tok.surface)
            btn.add_css_class("token-chip")
            if not tok.is_content_word:
                btn.add_css_class("token-chip-func")
            tip_parts = [f"词块: {tok.surface}"]
            if tok.base_form and tok.base_form != tok.surface:
                tip_parts.append(f"原形: {tok.base_form}")
            if tok.reading and tok.reading != tok.surface:
                tip_parts.append(f"读音: {tok.reading}")
            if tok.pos:
                tip_parts.append(tok.pos)
            tip_parts.append("点击设为词条 · Shift+点击连选短语")
            btn.set_tooltip_text(" · ".join(tip_parts))
            btn.connect(
                "clicked",
                lambda *_a, i=idx: self.select_sentence_token(
                    i, extend_selection=self._is_shift_pressed()
                ),
            )
            self._token_buttons[idx] = btn
            self.sentence_tokens_flow.append(btn)

        # Highlight matching token if a bolded span already exists in raw sentence
        self._highlight_existing_bold_token(raw)
        self.sentence_tokens_revealer.set_reveal_child(bool(tokens))
        self._rerank_english_pos_for_current_sentence()

    def _highlight_existing_bold_token(self, raw_sentence: str) -> None:
        if "<b>" not in raw_sentence.lower():
            return
        low = raw_sentence.lower()
        b_start = low.find("<b>")
        b_end = low.find("</b>", b_start + 3)
        if b_start == -1 or b_end == -1:
            return
        plain_start = len(strip_bold_tags(raw_sentence[:b_start]))
        plain_end = plain_start + len(strip_bold_tags(raw_sentence[b_start + 3 : b_end]))
        matched = [
            i
            for i, t in enumerate(self._sentence_tokens)
            if not t.is_punctuation and t.start >= plain_start and t.end <= plain_end
        ]
        if matched:
            self._set_active_token_range((matched[0], matched[-1]))

    def _set_active_token_range(self, token_range: tuple[int, int] | None) -> None:
        self._selected_token_range = token_range
        lo, hi = token_range if token_range is not None else (-1, -1)
        for idx, btn in enumerate(self._token_buttons):
            if btn is None:
                continue
            if lo <= idx <= hi:
                btn.add_css_class("token-chip-active")
            else:
                btn.remove_css_class("token-chip-active")

    def select_sentence_token(self, index: int, *, extend_selection: bool = False) -> None:
        """Select one token (or a Shift+click range) from the sentence chips as target Expression."""
        if not (0 <= index < len(self._sentence_tokens)):
            return
        if extend_selection and self._selected_token_range is not None:
            anchor = self._selected_token_range[0]
            lo, hi = min(anchor, index), max(anchor, index)
        else:
            lo = hi = index

        self._set_active_token_range((lo, hi))
        plain = strip_bold_tags(_get_text(self.sentence_view))
        start = self._sentence_tokens[lo].start
        end = self._sentence_tokens[hi].end
        if lo == hi:
            tok = self._sentence_tokens[lo]
            target_expr = (
                tok.base_form
                if (tok.base_form and tok.base_form != "*")
                else tok.surface
            )
        else:
            target_expr = plain[start:end].strip()

        if not target_expr:
            return
        self._apply_sentence_target_selection(target_expr, start, end)

    def apply_sentence_selection_as_expression(self) -> None:
        """Use the currently highlighted text inside sentence_view as the target Expression."""
        buf = self.sentence_view.get_buffer()
        bounds = buf.get_selection_bounds()
        if not bounds:
            return
        it_start, it_end = bounds
        raw_before = buf.get_text(buf.get_start_iter(), it_start, True)
        raw_selected = buf.get_text(it_start, it_end, True)
        plain_selected = strip_bold_tags(raw_selected)
        stripped = plain_selected.strip()
        if not stripped:
            return
        lead_ws = len(plain_selected) - len(plain_selected.lstrip())
        plain_start = len(strip_bold_tags(raw_before)) + lead_ws
        plain_end = plain_start + len(stripped)
        self._set_active_token_range(None)
        self._apply_sentence_target_selection(stripped, plain_start, plain_end)
        self._highlight_existing_bold_token(_get_text(self.sentence_view))
        self.selection_to_expr_btn.set_visible(False)

    def _preferred_context_card_type(self) -> CardType:
        """Return preferred Lapis card type for word-with-sentence mining."""
        cfg_ct = (self.config.default_card_type or "").strip().lower()
        if cfg_ct in (
            CardType.WORD_AND_SENTENCE.value,
            CardType.CLICK.value,
            CardType.AUDIO.value,
        ):
            return CardType(cfg_ct)
        return CardType.WORD_AND_SENTENCE

    def _apply_sentence_target_selection(
        self, target_expr: str, plain_start: int, plain_end: int
    ) -> None:
        raw_sent = _get_text(self.sentence_view)
        bolded = apply_bold_span(raw_sent, plain_start, plain_end)
        self._set_sentence_programmatic(bolded)
        self._sync_sentence_furigana(bolded)

        # Reset stale word-specific fields while preserving Sentence, Picture, and Token Chips
        self._clear_word_fields()
        self.expression_entry.set_text(target_expr)

        # Auto-switch from Vocab/Sentence to a context-aware card type; keep user's Click/Audio/Word+Sent choice
        if self.get_card_type() in (CardType.VOCAB, CardType.SENTENCE):
            self.set_card_type(self._preferred_context_card_type())

        self.status_label.set_text(f"已选定词条: {target_expr}")
        if self.services.lookup_engine is not None:
            self.trigger_lookup(auto_fill_if_empty=True, allow_sentence_redirect=False)
        else:
            self._maybe_auto_fetch_audio(reset_source_order=True)

    def stage_sentence(
        self,
        text: str,
        *,
        auto_card_type: bool = True,
        clear_expression: bool = True,
    ) -> None:
        """Stage a detected sentence into Sentence view and reveal 1-click Token Chips."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._auto_switch_language(cleaned)
        if clear_expression:
            self._clear_word_fields()
        self._set_sentence_programmatic(cleaned)
        self.refresh_sentence_tokens(cleaned)
        self._sync_sentence_furigana(cleaned)
        if auto_card_type:
            self.set_card_type(CardType.SENTENCE)
        self.status_label.set_text("检测到句子：点选下方词块设为词条，或直接制整句卡")

    def highlight_expression_in_sentence(self) -> None:
        expr = self.expression_entry.get_text().strip()
        sent = _get_text(self.sentence_view)
        if not expr or not sent:
            return
        plain = strip_bold_tags(sent)
        idx = plain.find(expr)
        if idx == -1:
            return
        bolded = apply_bold_span(plain, idx, idx + len(expr))
        self._set_sentence_programmatic(bolded)
        self._sync_sentence_furigana(bolded)
        self._highlight_existing_bold_token(bolded)
