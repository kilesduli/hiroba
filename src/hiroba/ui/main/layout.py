"""GTK4 widget tree construction for Hiroba MainWindow."""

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


class MainWindowLayoutMixin:
    """GTK4 widget tree construction for Hiroba MainWindow."""

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        self.toolbar_view = Adw.ToolbarView()
        self.toast_overlay.set_child(self.toolbar_view)
        self.set_content(self.toast_overlay)

        self._build_header_bar()
        self._build_main_content()
        self._build_bottom_bar()

    def _build_header_bar(self) -> None:
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_centering_policy(Adw.CenteringPolicy.LOOSE)

        # Left: compact AnkiConnect status indicator button
        self.anki_status_btn = Gtk.Button()
        self.anki_status_btn.add_css_class("flat")
        self.anki_status_btn.add_css_class("anki-status-btn")
        self.anki_status_btn.set_tooltip_text("AnkiConnect 未连接（点击重试）")
        self.anki_status_btn.connect("clicked", lambda *_: self.refresh_anki_status())

        status_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.anki_status_dot = Gtk.Box()
        self.anki_status_dot.set_valign(Gtk.Align.CENTER)
        self.anki_status_dot.add_css_class("status-dot")
        self.anki_status_dot.add_css_class("status-dot-err")
        self.anki_status_label = Gtk.Label(label="Anki")
        status_inner.append(self.anki_status_dot)
        status_inner.append(self.anki_status_label)
        self.anki_status_btn.set_child(status_inner)
        self.header_bar.pack_start(self.anki_status_btn)

        # Center: concise title
        self.title_widget = Adw.WindowTitle(title="Hiroba", subtitle="")
        self.header_bar.set_title_widget(self.title_widget)

        # Right: Settings, Clipboard OCR, Screenshot OCR (pack_end inserts right-to-left)
        self.settings_btn = Gtk.Button(icon_name="emblem-system-symbolic")
        self.settings_btn.set_tooltip_text("设置")
        self.settings_btn.connect("clicked", lambda *_: self.open_settings())
        self.header_bar.pack_end(self.settings_btn)

        self.log_btn = Gtk.Button(icon_name="utilities-terminal-symbolic")
        self.log_btn.set_tooltip_text("查看实时处理日志 (Ctrl+Shift+L)")
        self.log_btn.connect("clicked", lambda *_: self.open_logs())
        self.header_bar.pack_end(self.log_btn)

        self.clipboard_ocr_btn = Gtk.Button(icon_name="edit-paste-symbolic")
        self.clipboard_ocr_btn.set_tooltip_text("剪贴板图片 OCR (Ctrl+Shift+V)")
        self.clipboard_ocr_btn.connect("clicked", lambda *_: self.trigger_clipboard_ocr())
        self.header_bar.pack_end(self.clipboard_ocr_btn)

        self.screenshot_ocr_btn = Gtk.Button(icon_name="camera-photo-symbolic")
        self.screenshot_ocr_btn.set_tooltip_text("区域截图 OCR (Ctrl+Shift+S)")
        self.screenshot_ocr_btn.connect("clicked", lambda *_: self.trigger_screenshot_ocr())
        self.header_bar.pack_end(self.screenshot_ocr_btn)

        self.toolbar_view.add_top_bar(self.header_bar)

    def _build_main_content(self) -> None:
        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_vexpand(True)

        self.body_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.body_box.set_margin_start(10)
        self.body_box.set_margin_end(10)
        self.body_box.set_margin_top(8)
        self.body_box.set_margin_bottom(10)
        self.scrolled.set_child(self.body_box)
        self.toolbar_view.set_content(self.scrolled)

        # 1. Top Quick-Lookup & Capture Card
        self._build_lookup_card()

        # 2. Compact Card Type & Lapis Metadata Strip
        self._build_metadata_strip()

        # 3. Collapsible Yomitan Lookup Drawer
        self._build_lookup_drawer()

        # 4. Definition, Sentence, Picture Preview & Advanced Expander
        self._build_editor_section()

    def _build_lookup_card(self) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.add_css_class("lapis-card")

        # Row 1: Expression + Yomitan Lookup + LLM Analyze
        expr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.expression_entry = Gtk.Entry()
        self.expression_entry.set_hexpand(True)
        self.expression_entry.set_placeholder_text("单词 / 复合词 / 句子，如 中国人")
        self.expression_entry.add_css_class("expression-entry")
        self.expression_entry.connect("changed", self._on_expression_changed)
        self.expression_entry.connect("activate", lambda *_: self.trigger_lookup())

        self.lookup_btn = Gtk.Button(label="查词")
        self.lookup_btn.add_css_class("compact-btn")
        self.lookup_btn.set_tooltip_text("使用 Yomitan 本地词典查询 (Enter)")
        self.lookup_btn.connect("clicked", lambda *_: self.trigger_lookup())

        self.llm_btn = Gtk.Button()
        self.llm_btn.add_css_class("compact-btn")
        self.llm_btn.add_css_class("accent")
        llm_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        llm_box.append(Gtk.Image.new_from_icon_name("starred-symbolic"))
        llm_box.append(Gtk.Label(label="AI"))
        self.llm_btn.set_child(llm_box)
        self.llm_btn.set_tooltip_text("AI 补全读音、释义与例句翻译 (Ctrl+Shift+A)")
        self.llm_btn.connect("clicked", lambda *_: self.trigger_llm_analyze())

        expr_row.append(self.expression_entry)
        expr_row.append(self.lookup_btn)
        expr_row.append(self.llm_btn)
        card.append(expr_row)

        # Row 2: Reading + Audio Controls
        read_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.reading_entry = Gtk.Entry()
        self.reading_entry.set_hexpand(True)
        self.reading_entry.set_placeholder_text("读音 / 假名，如 ちゅうごくじん")
        self.reading_entry.add_css_class("compact-entry")
        self.reading_entry.connect("changed", self._on_reading_changed)

        audio_group = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        audio_group.add_css_class("linked")

        self.fetch_audio_btn = Gtk.Button(icon_name="audio-volume-high-symbolic")
        self.fetch_audio_btn.add_css_class("compact-btn")
        self.fetch_audio_btn.set_tooltip_text("获取并播放发音音频")
        self.fetch_audio_btn.connect("clicked", lambda *_: self.trigger_fetch_audio(auto_triggered=False))

        self.audio_source_btn = Gtk.MenuButton()
        self.audio_source_btn.add_css_class("compact-btn")
        self.audio_source_btn.set_tooltip_text("选择音频来源（切换后立即获取并播放）")
        self._build_audio_source_popover()

        self.record_audio_btn = Gtk.ToggleButton()
        self.record_audio_btn.set_icon_name("audio-input-microphone-symbolic")
        self.record_audio_btn.add_css_class("compact-btn")
        self.record_audio_btn.set_tooltip_text("麦克风录制自定义发音（再次点击停止）")
        self.record_audio_btn.connect("toggled", self._on_record_toggled)

        audio_group.append(self.fetch_audio_btn)
        audio_group.append(self.audio_source_btn)
        audio_group.append(self.record_audio_btn)

        read_row.append(self.reading_entry)
        read_row.append(audio_group)
        card.append(read_row)

        # Row 3: Furigana + Auto-sync indicator + Audio Badge
        furi_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.furigana_entry = Gtk.Entry()
        self.furigana_entry.set_hexpand(True)
        self.furigana_entry.set_placeholder_text("振假名（自动生成），如 中国人[ちゅうごくじん]")
        self.furigana_entry.add_css_class("compact-entry")
        self.furigana_entry.connect("changed", self._on_furigana_changed)

        self.reset_furigana_btn = Gtk.Button(icon_name="view-refresh-symbolic")
        self.reset_furigana_btn.add_css_class("flat")
        self.reset_furigana_btn.add_css_class("tiny-btn")
        self.reset_furigana_btn.set_tooltip_text("重新根据单词与读音自动生成振假名")
        self.reset_furigana_btn.set_visible(False)
        self.reset_furigana_btn.connect("clicked", lambda *_: self.reset_auto_furigana())

        # Compact pitch accent numeric input (e.g. "0", "5", "0,2")
        self.pitch_entry = Gtk.Entry()
        self.pitch_entry.set_width_chars(5)
        self.pitch_entry.set_max_width_chars(8)
        self.pitch_entry.set_placeholder_text("声调")
        self.pitch_entry.add_css_class("compact-entry")
        self.pitch_entry.set_tooltip_text(
            "日语声调核数字（如 0、5 或 0,2）。导入 Kanjium 等声调词典或使用 AI 查词时自动填充，也可手动输入"
        )
        self.pitch_entry.connect("changed", self._on_pitch_changed)

        # English-only compact Part-of-Speech entry (shown in English mode instead of furigana + pitch)
        self.pos_entry = Gtk.Entry()
        self.pos_entry.set_hexpand(True)
        self.pos_entry.set_placeholder_text("词性（如 noun / verb / adj. / phrasal verb）")
        self.pos_entry.add_css_class("compact-entry")
        self.pos_entry.set_visible(False)
        self.pos_entry.connect("changed", lambda *_: self._schedule_duplicate_check())

        # Compact audio badge (visible when audio is attached or recording)
        self.audio_badge_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        self.audio_badge_box.add_css_class("pill-audio")
        self.audio_badge_box.set_visible(False)
        self.audio_badge_box.set_valign(Gtk.Align.CENTER)
        self.audio_badge_label = Gtk.Label(label="♪ 音频")
        self.audio_clear_btn = Gtk.Button(icon_name="window-close-symbolic")
        self.audio_clear_btn.add_css_class("flat")
        self.audio_clear_btn.add_css_class("tiny-btn")
        self.audio_clear_btn.set_tooltip_text("移除音频附件")
        self.audio_clear_btn.connect("clicked", lambda *_: self.set_audio_attachment(None))
        self.audio_badge_box.append(self.audio_badge_label)
        self.audio_badge_box.append(self.audio_clear_btn)

        furi_row.append(self.furigana_entry)
        furi_row.append(self.reset_furigana_btn)
        furi_row.append(self.pitch_entry)
        furi_row.append(self.pos_entry)
        furi_row.append(self.audio_badge_box)
        card.append(furi_row)

        self.body_box.append(card)

    def _build_metadata_strip(self) -> None:
        strip = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        # Card Type segmented toggle
        self.card_type_group = Adw.ToggleGroup()
        self.card_type_group.set_homogeneous(True)
        self.card_type_group.add_css_class("card-type-group")
        for card_type, label, tooltip in CARD_TYPE_ITEMS:
            toggle = Adw.Toggle(name=card_type.value, label=label, tooltip=tooltip)
            self.card_type_group.add(toggle)
        self.card_type_group.set_active_name(CardType.VOCAB.value)
        strip.append(self.card_type_group)

        # Deck selector + Pitch/Freq/Duplicate badges row
        meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        deck_lbl = Gtk.Label(label="牌组")
        deck_lbl.add_css_class("section-label")
        self.deck_model = Gtk.StringList.new([self.config.default_deck or "japanese"])
        self.deck_dropdown = Gtk.DropDown(model=self.deck_model)
        self.deck_dropdown.set_selected(0)
        self.deck_dropdown.set_tooltip_text("目标 Anki 牌组")

        self.lang_mode_btn = Gtk.Button(label="日语")
        self.lang_mode_btn.add_css_class("flat")
        self.lang_mode_btn.add_css_class("tiny-btn")
        self.lang_mode_btn.set_tooltip_text("当前语言模式（根据抓取/输入内容自动切换，点击也可手动切换）")
        self.lang_mode_btn.connect(
            "clicked",
            lambda *_: self.set_language_mode("en" if self._language_mode == "ja" else "ja"),
        )

        meta_row.append(deck_lbl)
        meta_row.append(self.deck_dropdown)
        meta_row.append(self.lang_mode_btn)

        # Badges container (pitch, freq, duplicate warning)
        self.badges_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self.badges_box.set_hexpand(True)
        self.badges_box.set_halign(Gtk.Align.END)

        self.pitch_badge = Gtk.Label(label="")
        self.pitch_badge.add_css_class("lapis-pill")
        self.pitch_badge.add_css_class("pill-pitch")
        self.pitch_badge.set_visible(False)
        self.pitch_badge.set_ellipsize(Pango.EllipsizeMode.END)

        self.freq_badge = Gtk.Label(label="")
        self.freq_badge.add_css_class("lapis-pill")
        self.freq_badge.add_css_class("pill-freq")
        self.freq_badge.set_visible(False)
        self.freq_badge.set_ellipsize(Pango.EllipsizeMode.END)

        self.dup_badge = Gtk.Label(label="⚠ 已存在")
        self.dup_badge.add_css_class("lapis-pill")
        self.dup_badge.add_css_class("pill-dup")
        self.dup_badge.set_visible(False)

        self.badges_box.append(self.pitch_badge)
        self.badges_box.append(self.freq_badge)
        self.badges_box.append(self.dup_badge)
        meta_row.append(self.badges_box)

        strip.append(meta_row)
        self.body_box.append(strip)

    def _build_lookup_drawer(self) -> None:
        self.lookup_revealer = Gtk.Revealer()
        self.lookup_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.lookup_revealer.set_transition_duration(180)
        self.lookup_revealer.set_reveal_child(False)

        drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        drawer.add_css_class("lookup-drawer")

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.lookup_title_label = Gtk.Label(label="词典查词结果")
        self.lookup_title_label.add_css_class("section-label")
        self.lookup_title_label.set_halign(Gtk.Align.START)
        self.lookup_title_label.set_hexpand(True)

        close_btn = Gtk.Button(icon_name="window-close-symbolic")
        close_btn.add_css_class("flat")
        close_btn.add_css_class("tiny-btn")
        close_btn.set_tooltip_text("收起词典结果")
        close_btn.connect("clicked", lambda *_: self.lookup_revealer.set_reveal_child(False))

        header.append(self.lookup_title_label)
        header.append(close_btn)
        drawer.append(header)

        # Compound word breakdown section
        self.compound_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        self.compound_box.set_visible(False)
        drawer.append(self.compound_box)

        # Exact entries list (capped height so window stays compact)
        self.lookup_list_scroll = Gtk.ScrolledWindow()
        self.lookup_list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.lookup_list_scroll.set_propagate_natural_height(True)
        self.lookup_list_scroll.set_max_content_height(155)

        self.lookup_entries_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        self.lookup_list_scroll.set_child(self.lookup_entries_box)
        drawer.append(self.lookup_list_scroll)

        self.lookup_revealer.set_child(drawer)
        self.body_box.append(self.lookup_revealer)

    def _build_editor_section(self) -> None:
        # MainDefinition
        def_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        def_lbl = Gtk.Label(label="主要释义 (MainDefinition)")
        def_lbl.add_css_class("section-label")
        def_lbl.set_halign(Gtk.Align.START)
        def_lbl.set_hexpand(True)
        def_header.append(def_lbl)
        self.body_box.append(def_header)

        self.main_def_view = Gtk.TextView()
        self.main_def_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.main_def_view.set_accepts_tab(False)
        def_scroll = Gtk.ScrolledWindow()
        def_scroll.add_css_class("compact-text-frame")
        def_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        def_scroll.set_min_content_height(64)
        def_scroll.set_max_content_height(130)
        def_scroll.set_child(self.main_def_view)
        self.body_box.append(def_scroll)

        # Sentence
        sent_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        sent_lbl = Gtk.Label(label="例句 / 原句 (Sentence)")
        sent_lbl.add_css_class("section-label")
        sent_lbl.set_halign(Gtk.Align.START)
        sent_lbl.set_hexpand(True)

        self.selection_to_expr_btn = Gtk.Button(label="选中设为词条")
        self.selection_to_expr_btn.add_css_class("suggested-action")
        self.selection_to_expr_btn.add_css_class("tiny-btn")
        self.selection_to_expr_btn.set_tooltip_text("将例句中鼠标选中的文字设为目标词条，自动标粗并查词")
        self.selection_to_expr_btn.set_visible(False)
        self.selection_to_expr_btn.connect("clicked", lambda *_: self.apply_sentence_selection_as_expression())

        self.keep_sentence_btn = Gtk.ToggleButton(label="保留例句")
        self.keep_sentence_btn.add_css_class("flat")
        self.keep_sentence_btn.add_css_class("tiny-btn")
        self.keep_sentence_btn.set_tooltip_text("制卡后保留当前例句与词块，方便连续点选句中多个生词")

        bold_btn = Gtk.Button(label="标粗词条")
        bold_btn.add_css_class("flat")
        bold_btn.add_css_class("tiny-btn")
        bold_btn.set_tooltip_text("在例句中用 <b>词条</b> 高亮当前单词并同步例句振假名")
        bold_btn.connect("clicked", lambda *_: self.highlight_expression_in_sentence())

        sent_header.append(sent_lbl)
        sent_header.append(self.selection_to_expr_btn)
        sent_header.append(self.keep_sentence_btn)
        sent_header.append(bold_btn)
        self.body_box.append(sent_header)

        self.sentence_view = Gtk.TextView()
        self.sentence_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.sentence_view.set_accepts_tab(False)
        sent_buf = self.sentence_view.get_buffer()
        sent_buf.connect("changed", self._on_sentence_changed)
        sent_buf.connect("notify::has-selection", self._on_sentence_selection_changed)
        sent_scroll = Gtk.ScrolledWindow()
        sent_scroll.add_css_class("compact-text-frame")
        sent_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sent_scroll.set_min_content_height(46)
        sent_scroll.set_max_content_height(100)
        sent_scroll.set_child(self.sentence_view)
        self.body_box.append(sent_scroll)

        # Interactive MeCab Token Chips bar (1-click word mining from sentence)
        self.sentence_tokens_revealer = Gtk.Revealer()
        self.sentence_tokens_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.sentence_tokens_revealer.set_transition_duration(150)
        self.sentence_tokens_revealer.set_reveal_child(False)

        tokens_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        tokens_bar.add_css_class("token-chips-bar")

        tokens_hint_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.tokens_hint_label = Gtk.Label(label="点选句中词块设为目标词（Shift+点击可连选短语）")
        self.tokens_hint_label.add_css_class("status-caption")
        self.tokens_hint_label.set_halign(Gtk.Align.START)
        self.tokens_hint_label.set_hexpand(True)
        tokens_hint_row.append(self.tokens_hint_label)
        tokens_bar.append(tokens_hint_row)

        self.sentence_tokens_flow = Gtk.FlowBox()
        self.sentence_tokens_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self.sentence_tokens_flow.set_homogeneous(False)
        self.sentence_tokens_flow.set_column_spacing(3)
        self.sentence_tokens_flow.set_row_spacing(4)
        self.sentence_tokens_flow.set_max_children_per_line(24)
        tokens_bar.append(self.sentence_tokens_flow)

        self.sentence_tokens_revealer.set_child(tokens_bar)
        self.body_box.append(self.sentence_tokens_revealer)

        # Screenshot / Picture Preview Strip
        self.picture_revealer = Gtk.Revealer()
        self.picture_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.picture_revealer.set_reveal_child(False)

        pic_strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        pic_strip.add_css_class("picture-strip")

        self.picture_thumb = Gtk.Picture()
        self.picture_thumb.set_size_request(56, 40)
        self.picture_thumb.set_content_fit(Gtk.ContentFit.COVER)
        self.picture_thumb.add_css_class("picture-thumb")

        pic_mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        pic_mid.set_hexpand(True)
        pic_mid.set_valign(Gtk.Align.CENTER)

        self.picture_attach_check = Gtk.CheckButton(label="附带截图到 Picture 字段")
        self.picture_attach_check.set_active(bool(self.config.ocr_attach_screenshot))
        self.picture_info_label = Gtk.Label(label="")
        self.picture_info_label.add_css_class("status-caption")
        self.picture_info_label.set_halign(Gtk.Align.START)
        self.picture_info_label.set_ellipsize(Pango.EllipsizeMode.END)

        pic_mid.append(self.picture_attach_check)
        pic_mid.append(self.picture_info_label)

        pic_clear_btn = Gtk.Button(icon_name="window-close-symbolic")
        pic_clear_btn.add_css_class("flat")
        pic_clear_btn.add_css_class("tiny-btn")
        pic_clear_btn.set_valign(Gtk.Align.CENTER)
        pic_clear_btn.set_tooltip_text("移除截图")
        pic_clear_btn.connect("clicked", lambda *_: self.set_picture_attachment(None))

        pic_strip.append(self.picture_thumb)
        pic_strip.append(pic_mid)
        pic_strip.append(pic_clear_btn)
        self.picture_revealer.set_child(pic_strip)
        self.body_box.append(self.picture_revealer)

        # Collapsible Advanced Fields Expander
        self.advanced_expander = Gtk.Expander(
            label="更多字段（例句振假名 / 词典详情 / 提示 / 标签）"
        )
        self.advanced_expander.set_expanded(False)

        adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        adv_box.set_margin_top(6)

        self.sentence_furigana_entry = Gtk.Entry()
        self.sentence_furigana_entry.set_placeholder_text("例句振假名 (SentenceFurigana)")
        self.sentence_furigana_entry.add_css_class("compact-entry")
        adv_box.append(self.sentence_furigana_entry)

        self.sentence_translation_entry = Gtk.Entry()
        self.sentence_translation_entry.set_placeholder_text("例句翻译 (SentenceTranslation)")
        self.sentence_translation_entry.add_css_class("compact-entry")
        self.sentence_translation_entry.set_visible(False)
        adv_box.append(self.sentence_translation_entry)

        gloss_lbl = Gtk.Label(label="详细词典释义 (Glossary HTML)")
        gloss_lbl.add_css_class("section-label")
        gloss_lbl.set_halign(Gtk.Align.START)
        adv_box.append(gloss_lbl)

        self.glossary_view = Gtk.TextView()
        self.glossary_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        gloss_scroll = Gtk.ScrolledWindow()
        gloss_scroll.add_css_class("compact-text-frame")
        gloss_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        gloss_scroll.set_min_content_height(56)
        gloss_scroll.set_max_content_height(100)
        gloss_scroll.set_child(self.glossary_view)
        adv_box.append(gloss_scroll)

        self.hint_entry = Gtk.Entry()
        self.hint_entry.set_placeholder_text("提示 (Hint)")
        self.hint_entry.add_css_class("compact-entry")
        adv_box.append(self.hint_entry)

        self.misc_info_entry = Gtk.Entry()
        self.misc_info_entry.set_placeholder_text("来源信息 (MiscInfo，如网页标题/URL)")
        self.misc_info_entry.add_css_class("compact-entry")
        adv_box.append(self.misc_info_entry)

        self.tags_entry = Gtk.Entry()
        self.tags_entry.set_hexpand(True)
        self.tags_entry.set_placeholder_text("标签（空格分隔），如 hiroba")
        self.tags_entry.add_css_class("compact-entry")
        adv_box.append(self.tags_entry)

        self.advanced_expander.set_child(adv_box)
        self.body_box.append(self.advanced_expander)

    def _build_bottom_bar(self) -> None:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.add_css_class("bottom-action-bar")

        self.clear_btn = Gtk.Button(label="清空")
        self.clear_btn.add_css_class("compact-btn")
        self.clear_btn.set_tooltip_text("清空当前表单内容")
        self.clear_btn.connect("clicked", lambda *_: self.clear_fields())

        self.spinner = Adw.Spinner()
        self.spinner.set_visible(False)

        self.status_label = Gtk.Label(label="就绪")
        self.status_label.add_css_class("status-caption")
        self.status_label.set_halign(Gtk.Align.START)
        self.status_label.set_hexpand(True)
        self.status_label.set_ellipsize(Pango.EllipsizeMode.END)

        self.add_btn = Gtk.Button(label="添加到 Anki")
        self.add_btn.add_css_class("suggested-action")
        self.add_btn.add_css_class("pill")
        self.add_btn.set_tooltip_text("添加到 Anki (Ctrl+Enter)")
        self.add_btn.connect("clicked", lambda *_: self.trigger_add_to_anki())

        bar.append(self.clear_btn)
        bar.append(self.spinner)
        bar.append(self.status_label)
        bar.append(self.add_btn)
        self.toolbar_view.add_bottom_bar(bar)
