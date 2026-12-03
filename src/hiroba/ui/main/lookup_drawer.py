"""Dictionary lookup results drawer and English interactive sense picker for Hiroba MainWindow."""

from __future__ import annotations

import logging
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Pango

from hiroba.models import LookupResult, TermEntry
from hiroba.ui.main.helpers import _get_text, _set_text
from hiroba.ui.services import (
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    summarize_compound_result,
    summarize_entry_text,
)

logger = logging.getLogger(__name__)


class MainWindowLookupDrawerMixin:
    """Dictionary lookup trigger, lookup results drawer rendering, and interactive sense picker."""

    @staticmethod
    def _collect_compound_entries(result: LookupResult) -> list[TermEntry]:
        """Collect representative TermEntries (falling back to summary-only entries) for compound components."""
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
        return comp_entries

    def _fill_glossary_from_entries(
        self,
        entries: list[TermEntry],
        *,
        only_if_empty: bool = False,
    ) -> None:
        """Render ``entries`` into ``glossary_view`` (optionally preserving existing content)."""
        if not entries:
            return
        if only_if_empty and _get_text(self.glossary_view).strip():
            return
        glossary_html = safe_format_glossary_html(entries)
        if glossary_html:
            _set_text(self.glossary_view, glossary_html)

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
        self._sense_pick_buttons.clear()

        has_compounds = bool(result.components)
        has_exact = bool(result.exact_entries)

        if not has_compounds and not has_exact:
            self.lookup_revealer.set_reveal_child(False)
            self.status_label.set_text("未在本地词典中找到结果")
            return

        if result.is_compound_fallback and has_compounds:
            self.lookup_title_label.set_text(f"复合词拆解 · {result.query}")
        else:
            self.lookup_title_label.set_text(f"词典查词 ({len(result.exact_entries)} 条)")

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
        else:
            fallback_entries = (
                result.exact_entries if has_exact else self._collect_compound_entries(result)
            )
            self._fill_glossary_from_entries(fallback_entries, only_if_empty=True)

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

        all_entries = (
            self._last_lookup.exact_entries
            if self._last_lookup and self._last_lookup.exact_entries
            else [entry]
        )
        self._fill_glossary_from_entries(all_entries, only_if_empty=True)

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
            self._set_reading_programmatic(reading, auto=False)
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
            self._last_lookup.exact_entries
            if self._last_lookup and self._last_lookup.exact_entries
            else [entry]
        )
        self._fill_glossary_from_entries(all_entries, only_if_empty=False)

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
                self._set_reading_programmatic(result.suggested_reading, auto=False)
            expr = self.expression_entry.get_text().strip() or result.query
            furi = result.suggested_furigana or safe_build_furigana(expr, result.suggested_reading)
            if furi:
                self._set_furigana_programmatic(furi, manual=False)

        summary = summarize_compound_result(result)
        if summary:
            _set_text(self.main_def_view, summary)

        self._fill_glossary_from_entries(
            self._collect_compound_entries(result),
            only_if_empty=False,
        )

        self.status_label.set_text("已填入复合词拆解结果")
        if auto_fetch_audio:
            self._maybe_auto_fetch_audio()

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
