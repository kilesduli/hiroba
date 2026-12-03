"""Dictionary lookup, entry drawer rendering, LLM/OCR/clipboard triggers."""

from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Pango

from hiroba.models import (
    CapturePayload,
    CardType,
    LLMAnalysisResult,
    LookupResult,
    OCRResult,
    TermEntry,
)
from hiroba.ui.main.helpers import (
    _get_text,
    _set_text,
)
from hiroba.ui.services import (
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    safe_parse_pitch_hint,
    summarize_compound_result,
    summarize_entry_text,
)

logger = logging.getLogger(__name__)


class MainWindowLookupDrawerMixin:
    """Dictionary lookup, entry drawer rendering, LLM/OCR/clipboard triggers."""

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
            self.reading_entry.set_text(payload.reading.strip())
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

    def apply_lookup_result(
        self, result: LookupResult, auto_fill_if_empty: bool = False
    ) -> None:
        """Render Yomitan lookup results (exact entries + compound breakdown) in the drawer."""
        self._last_lookup = result

        # Update pitch & frequency metadata + badges (or English POS in English mode)
        if self._language_mode == "en":
            self._set_pitch_entries([], "", update_entry=True)
            if result.exact_entries:
                from hiroba.language import extract_english_pos_from_entries

                cur_sent = _get_text(self.sentence_view).strip()
                pos_val = extract_english_pos_from_entries(
                    result.exact_entries,
                    word=result.query or self.expression_entry.get_text().strip(),
                    sentence=cur_sent,
                    use_external_tagger=bool(self.config.use_english_pos_tagger),
                )
                if pos_val:
                    self.pos_entry.set_text(pos_val)
        else:
            reading_for_pitch = result.suggested_reading or self.reading_entry.get_text().strip()
            is_verb_or_adj = False
            if result.exact_entries:
                top_tags = [
                    t.lower()
                    for t in (result.exact_entries[0].rules + result.exact_entries[0].definition_tags)
                ]
                is_verb_or_adj = any(
                    t in ("v1", "v5", "vk", "vs", "vz", "adj-i", "v", "vt", "vi", "動詞", "形容詞")
                    or t.startswith(("v5", "v1", "vs", "adj-i"))
                    for t in top_tags
                )
            self._set_pitch_entries(
                result.pitches,
                reading_for_pitch,
                is_verb_or_adj=is_verb_or_adj,
                update_entry=True,
            )

        self._frequency_html, self._freq_sort = safe_format_frequency_fields(result.frequencies)
        if result.frequencies:
            top_f = result.frequencies[0]
            self.freq_badge.set_text(f"{top_f.dictionary} {top_f.display_value}")
            self.freq_badge.set_tooltip_text(
                ", ".join(f"{f.dictionary}: {f.display_value}" for f in result.frequencies[:4])
            )
            self.freq_badge.set_visible(True)
        else:
            self.freq_badge.set_visible(False)

        # Clear previous drawer children
        self._clear_box(self.compound_box)
        self._clear_box(self.lookup_entries_box)

        has_compounds = bool(result.components)
        has_exact = bool(result.exact_entries)

        if not has_compounds and not has_exact:
            self.lookup_revealer.set_reveal_child(False)
            self.status_label.set_text("未在本地词典中找到结果")
            return

        if result.is_compound_fallback and has_compounds:
            self.lookup_title_label.set_text(f"复合词拆解 · {result.query}")
        else:
            self.lookup_title_label.set_text(
                f"词典查词 ({len(result.exact_entries)} 条)"
            )

        # Render compound breakdown bar if components exist
        if has_compounds:
            self.compound_box.set_visible(True)
            chips_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            chips_row.set_hexpand(True)

            for idx, comp in enumerate(result.components):
                if idx > 0:
                    plus = Gtk.Label(label="+")
                    plus.add_css_class("status-caption")
                    chips_row.append(plus)
                chip_txt = f"{comp.text} [{comp.reading}]" if comp.reading else comp.text
                chip = Gtk.Label(label=chip_txt)
                chip.add_css_class("pill-compound")
                if comp.summary:
                    chip.set_tooltip_text(comp.summary)
                chips_row.append(chip)

            if result.suggested_reading:
                arrow = Gtk.Label(label=f"→ {result.suggested_reading}")
                arrow.add_css_class("section-label")
                arrow.set_margin_start(4)
                chips_row.append(arrow)

            self.compound_box.append(chips_row)

            # Component summary preview
            summary_text = summarize_compound_result(result)
            if summary_text:
                comp_summary = Gtk.Label(label=summary_text.replace("\n", " ｜ "))
                comp_summary.set_halign(Gtk.Align.START)
                comp_summary.set_wrap(True)
                comp_summary.set_xalign(0.0)
                comp_summary.add_css_class("status-caption")
                self.compound_box.append(comp_summary)

            btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            fill_all_btn = Gtk.Button(label="填入读音与释义")
            fill_all_btn.add_css_class("tiny-btn")
            fill_all_btn.add_css_class("suggested-action")
            fill_all_btn.connect(
                "clicked", lambda *_, r=result: self._apply_compound_fill(r, include_reading=True)
            )

            fill_def_btn = Gtk.Button(label="仅填入释义")
            fill_def_btn.add_css_class("tiny-btn")
            fill_def_btn.connect(
                "clicked", lambda *_, r=result: self._apply_compound_fill(r, include_reading=False)
            )
            btn_row.append(fill_all_btn)
            btn_row.append(fill_def_btn)
            self.compound_box.append(btn_row)
        else:
            self.compound_box.set_visible(False)

        # Render exact entries
        self._sense_pick_buttons: list[tuple[Gtk.Button, str]] = []
        self.lookup_list_scroll.set_visible(has_exact)
        for entry in result.exact_entries[:8]:
            self.lookup_entries_box.append(self._make_entry_row(entry))

        self.lookup_revealer.set_reveal_child(True)

        # Auto-fill reading, furigana, and empty definition/glossary right on lookup
        cur_reading = self.reading_entry.get_text().strip()
        if result.suggested_reading and (not cur_reading or self._reading_auto_filled):
            self._set_reading_programmatic(result.suggested_reading, auto=True)
            expr = self.expression_entry.get_text().strip() or result.query
            furi = result.suggested_furigana or safe_build_furigana(expr, result.suggested_reading)
            if furi and not self._furigana_manual:
                self._set_furigana_programmatic(furi, manual=False)
        elif result.suggested_furigana and not self.furigana_entry.get_text().strip():
            self._set_furigana_programmatic(result.suggested_furigana, manual=False)

        if auto_fill_if_empty and not _get_text(self.main_def_view).strip():
            if has_exact:
                self._apply_entry_fill(
                    result.exact_entries[0],
                    include_reading=False,
                    auto_fetch_audio=False,
                )
            elif has_compounds:
                self._apply_compound_fill(
                    result,
                    include_reading=False,
                    auto_fetch_audio=False,
                )
        elif not _get_text(self.glossary_view).strip():
            if has_exact:
                g_html = safe_format_glossary_html(result.exact_entries)
                if g_html:
                    _set_text(self.glossary_view, g_html)
            elif has_compounds:
                comp_entries = [e for c in result.components for e in c.entries[:2]]
                if comp_entries:
                    _set_text(self.glossary_view, safe_format_glossary_html(comp_entries))

        # After clicking 查词, automatically request audio in priority order
        self._maybe_auto_fetch_audio(
            reading_override=result.suggested_reading or None,
            reset_source_order=True,
        )

    def _make_entry_row(self, entry: TermEntry) -> Gtk.Widget:
        from hiroba.formatting import get_selectable_english_senses

        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        row.add_css_class("lookup-entry-row")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        head_txt = entry.expression
        if entry.reading and entry.reading != entry.expression:
            head_txt = f"{entry.expression} [{entry.reading}]"
        head_lbl = Gtk.Label(label=head_txt)
        head_lbl.set_halign(Gtk.Align.START)
        head_lbl.set_hexpand(True)
        head_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        head_lbl.add_css_class("heading")

        dict_lbl = Gtk.Label(label=entry.dictionary or "词典")
        dict_lbl.add_css_class("dict-tag")

        top.append(head_lbl)
        cur_sent = _get_text(self.sentence_view).strip()

        en_matched_pos: str | None = None
        en_sections: list[Any] = []
        if self._language_mode == "en":
            en_matched_pos, en_sections = get_selectable_english_senses(
                entry,
                sentence=cur_sent,
                use_external_tagger=bool(self.config.use_english_pos_tagger),
            )
            if en_matched_pos:
                pos_label = en_matched_pos
            elif en_sections:
                pos_label = " · ".join(s.pos for s in en_sections)
            else:
                from hiroba.language import extract_english_pos_from_entries

                pos_label = extract_english_pos_from_entries(
                    [entry],
                    word=entry.expression,
                    sentence=cur_sent,
                    use_external_tagger=bool(self.config.use_english_pos_tagger),
                )
            if pos_label:
                pos_pill = Gtk.Label(label=pos_label)
                pos_pill.add_css_class("dict-tag")
                top.append(pos_pill)
        top.append(dict_lbl)
        row.append(top)

        if self._language_mode == "en" and en_sections:
            if en_matched_pos:
                primary_secs = [s for s in en_sections if s.pos == en_matched_pos]
                extra_secs = [s for s in en_sections if s.pos != en_matched_pos]
            else:
                primary_secs = list(en_sections)
                extra_secs = []

            hint_txt = (
                f"已匹配词性 [{en_matched_pos}] · 点击单条替换，点 + 追加多条"
                if en_matched_pos
                else "未确定唯一词性 · 已列出全部释义，点击单条替换，点 + 追加"
            )
            hint_lbl = Gtk.Label(label=hint_txt)
            hint_lbl.set_halign(Gtk.Align.START)
            hint_lbl.add_css_class("status-caption")
            row.append(hint_lbl)

            def _build_section_box(sec: Any, show_header: bool) -> Gtk.Box:
                sec_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                if show_header:
                    hdr = Gtk.Label(label=f"[{sec.pos}] ({len(sec.definitions)} 条)")
                    hdr.set_halign(Gtk.Align.START)
                    hdr.add_css_class("sense-pos-header")
                    sec_box.append(hdr)
                for idx, d_txt in enumerate(sec.definitions, start=1):
                    line_key = f"[{sec.pos}] {d_txt}"
                    item_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)

                    pick_lbl = Gtk.Label(label=f"{idx}. {d_txt}")
                    pick_lbl.set_halign(Gtk.Align.START)
                    pick_lbl.set_xalign(0.0)
                    pick_lbl.set_wrap(True)
                    pick_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                    pick_lbl.set_hexpand(True)

                    pick_btn = Gtk.Button()
                    pick_btn.set_child(pick_lbl)
                    pick_btn.add_css_class("flat")
                    pick_btn.add_css_class("sense-pick-btn")
                    pick_btn.set_hexpand(True)
                    pick_btn.set_tooltip_text("点击将此释义填入「主要释义」并同步词性")
                    pick_btn.connect(
                        "clicked",
                        lambda *_, e=entry, p=sec.pos, d=d_txt: self.select_english_sense(
                            e, p, d, append=False
                        ),
                    )
                    self._sense_pick_buttons.append((pick_btn, line_key))

                    add_btn = Gtk.Button(label="+")
                    add_btn.add_css_class("flat")
                    add_btn.add_css_class("sense-append-btn")
                    add_btn.set_valign(Gtk.Align.CENTER)
                    add_btn.set_tooltip_text("追加此释义到「主要释义」（支持多选）")
                    add_btn.connect(
                        "clicked",
                        lambda *_, e=entry, p=sec.pos, d=d_txt: self.select_english_sense(
                            e, p, d, append=True
                        ),
                    )

                    item_row.append(pick_btn)
                    item_row.append(add_btn)
                    sec_box.append(item_row)
                return sec_box

            show_primary_header = len(primary_secs) > 1 or bool(extra_secs)
            for sec in primary_secs:
                row.append(_build_section_box(sec, show_header=show_primary_header))

            if extra_secs:
                extra_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                extra_box.set_visible(False)
                for sec in extra_secs:
                    extra_box.append(_build_section_box(sec, show_header=True))

                extra_desc = " / ".join(f"{s.pos}·{len(s.definitions)}条" for s in extra_secs)
                toggle_btn = Gtk.Button(label=f"展开其余词性 ({extra_desc})")
                toggle_btn.add_css_class("flat")
                toggle_btn.add_css_class("tiny-btn")
                toggle_btn.set_halign(Gtk.Align.START)

                def _toggle_extra(btn: Gtk.Button, box: Gtk.Box = extra_box, desc: str = extra_desc) -> None:
                    now_vis = not box.get_visible()
                    box.set_visible(now_vis)
                    btn.set_label("收起其余词性" if now_vis else f"展开其余词性 ({desc})")

                toggle_btn.connect("clicked", _toggle_extra)
                row.append(toggle_btn)
                row.append(extra_box)

            actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            b_both = Gtk.Button(label="填入读音与摘要")
            b_both.add_css_class("tiny-btn")
            b_both.connect("clicked", lambda *_, e=entry: self._apply_entry_fill(e, include_reading=True))
            actions.append(b_both)

            if entry.reading:
                b_read = Gtk.Button(label="仅填入音标")
                b_read.add_css_class("tiny-btn")
                b_read.connect(
                    "clicked",
                    lambda *_, r=entry.reading: self._set_reading_programmatic(r, auto=False),
                )
                actions.append(b_read)

            row.append(actions)
            self._sync_sense_pick_highlights()
            return row

        summary = summarize_entry_text(
            entry,
            sentence=cur_sent,
            use_external_tagger=bool(self.config.use_english_pos_tagger),
        )
        if summary:
            gloss_lbl = Gtk.Label(label=summary)
            gloss_lbl.set_halign(Gtk.Align.START)
            gloss_lbl.set_xalign(0.0)
            gloss_lbl.set_wrap(True)
            gloss_lbl.set_lines(3 if self._language_mode == "en" else 2)
            gloss_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            row.append(gloss_lbl)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        b_both = Gtk.Button(label="填入读音与释义")
        b_both.add_css_class("tiny-btn")
        b_both.connect("clicked", lambda *_, e=entry: self._apply_entry_fill(e, include_reading=True))

        b_def = Gtk.Button(label="仅填入释义")
        b_def.add_css_class("tiny-btn")
        b_def.connect("clicked", lambda *_, e=entry: self._apply_entry_fill(e, include_reading=False))

        actions.append(b_both)
        actions.append(b_def)
        row.append(actions)
        return row

    def _sync_sense_pick_highlights(self) -> None:
        buttons = getattr(self, "_sense_pick_buttons", None)
        if not buttons:
            return
        active_lines = {ln.strip() for ln in _get_text(self.main_def_view).splitlines() if ln.strip()}
        for btn, line_key in buttons:
            if line_key in active_lines:
                btn.add_css_class("sense-pick-btn-active")
            else:
                btn.remove_css_class("sense-pick-btn-active")

    def select_english_sense(
        self,
        entry: TermEntry,
        pos: str,
        definition: str,
        *,
        append: bool = False,
    ) -> None:
        """Pick one specific English sense from the lookup drawer (replace or append)."""
        pos_clean = (pos or "").strip()
        def_clean = (definition or "").strip()
        if not def_clean:
            return
        formatted = f"[{pos_clean}] {def_clean}" if pos_clean else def_clean

        if append:
            existing_lines = [ln.strip() for ln in _get_text(self.main_def_view).splitlines() if ln.strip()]
            if formatted not in existing_lines:
                existing_lines.append(formatted)
            _set_text(self.main_def_view, "\n".join(existing_lines))
            if pos_clean:
                cur_pos_parts = [p.strip() for p in self.pos_entry.get_text().split("·") if p.strip()]
                if pos_clean not in cur_pos_parts:
                    cur_pos_parts.append(pos_clean)
                self.pos_entry.set_text(" · ".join(cur_pos_parts))
        else:
            _set_text(self.main_def_view, formatted)
            if pos_clean:
                self.pos_entry.set_text(pos_clean)

        if entry.reading and not self.reading_entry.get_text().strip():
            self._set_reading_programmatic(entry.reading, auto=True)

        if not _get_text(self.glossary_view).strip():
            all_entries = (
                self._last_lookup.exact_entries if self._last_lookup and self._last_lookup.exact_entries else [entry]
            )
            glossary_html = safe_format_glossary_html(all_entries)
            if glossary_html:
                _set_text(self.glossary_view, glossary_html)

        self._sync_sense_pick_highlights()
        verb_txt = "已追加释义" if append else "已选择释义"
        self.status_label.set_text(f"{verb_txt}: {formatted[:48]}")

    def _apply_entry_fill(
        self,
        entry: TermEntry,
        include_reading: bool = True,
        *,
        auto_fetch_audio: bool = True,
    ) -> None:
        if include_reading:
            reading = entry.reading or entry.expression
            self.reading_entry.set_text(reading)
            self._furigana_manual = False
            self._sync_auto_furigana()

        cur_sent = _get_text(self.sentence_view).strip()
        if self._language_mode == "en":
            from hiroba.language import extract_english_pos_from_entries

            pos_val = extract_english_pos_from_entries(
                [entry],
                word=entry.expression,
                sentence=cur_sent,
                use_external_tagger=bool(self.config.use_english_pos_tagger),
            )
            if pos_val:
                self.pos_entry.set_text(pos_val)

        summary = summarize_entry_text(
            entry,
            sentence=cur_sent,
            use_external_tagger=bool(self.config.use_english_pos_tagger),
        )
        if summary:
            _set_text(self.main_def_view, summary)

        all_entries = (
            self._last_lookup.exact_entries if self._last_lookup and self._last_lookup.exact_entries else [entry]
        )
        glossary_html = safe_format_glossary_html(all_entries)
        if glossary_html:
            _set_text(self.glossary_view, glossary_html)

        self._sync_sense_pick_highlights()
        self.status_label.set_text(f"已填入: {entry.expression}")
        if auto_fetch_audio:
            self._maybe_auto_fetch_audio()

    def _apply_compound_fill(
        self,
        result: LookupResult,
        include_reading: bool = True,
        *,
        auto_fetch_audio: bool = True,
    ) -> None:
        if include_reading:
            if result.suggested_reading:
                self.reading_entry.set_text(result.suggested_reading)
            expr = self.expression_entry.get_text().strip() or result.query
            furi = result.suggested_furigana or safe_build_furigana(expr, result.suggested_reading)
            if furi:
                self._set_furigana_programmatic(furi, manual=False)

        summary = summarize_compound_result(result)
        if summary:
            _set_text(self.main_def_view, summary)

        comp_entries: list[TermEntry] = []
        for comp in result.components:
            if comp.entries:
                comp_entries.extend(comp.entries[:2])
            elif comp.summary:
                comp_entries.append(
                    TermEntry(
                        expression=comp.text,
                        reading=comp.reading,
                        dictionary="复合词拆解",
                        glossary_text=[comp.summary],
                    )
                )
        if comp_entries:
            _set_text(self.glossary_view, safe_format_glossary_html(comp_entries))

        self.status_label.set_text("已填入复合词拆解结果")
        if auto_fetch_audio:
            self._maybe_auto_fetch_audio()

    def apply_llm_result(self, result: LLMAnalysisResult) -> None:
        """Apply structured output from LLMClient.analyze_expression."""
        if result.reading:
            self.reading_entry.set_text(result.reading.strip())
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

    def trigger_lookup(
        self,
        auto_fill_if_empty: bool = True,
        *,
        allow_sentence_redirect: bool = True,
    ) -> None:
        expr = self.expression_entry.get_text().strip()
        if not expr:
            self.show_toast("请先输入要查询的单词")
            self.focus_expression()
            return

        # Smart single-entry routing: pasting a full sentence into top box stages it with Token Chips
        if (
            allow_sentence_redirect
            and not _get_text(self.sentence_view).strip()
            and self._is_sentence_text(expr)
        ):
            self.stage_sentence(expr, auto_card_type=True, clear_expression=True)
            self.show_toast("检测到句子：点选下方词块即可查词制卡")
            return

        engine = self.services.lookup_engine
        if engine is None:
            self.show_toast("尚未初始化本地词典引擎")
            return

        self._set_busy(True, f"正在查询「{expr[:14]}」...")

        cur_sent = _get_text(self.sentence_view).strip()

        def _work() -> LookupResult:
            if cur_sent:
                try:
                    return engine.lookup(expr, sentence=cur_sent)
                except TypeError:
                    pass
            return engine.lookup(expr)

        def _ok(result: LookupResult) -> None:
            self._set_busy(False)
            self.apply_lookup_result(result, auto_fill_if_empty=auto_fill_if_empty)

        def _err(exc: Exception) -> None:
            self._set_busy(False, "查词失败")
            self.show_toast(f"查词失败: {exc}")

        self._tasks.submit(
            _work,
            _ok,
            _err,
            key="lookup",
            on_discard=lambda: self._set_busy(False),
        )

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
