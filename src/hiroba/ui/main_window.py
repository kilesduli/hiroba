"""Compact GTK4 + Libadwaita main window for Hiroba."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

logger = logging.getLogger(__name__)

from hiroba.models import (
    CapturePayload,
    CardType,
    LLMAnalysisResult,
    LapisNoteDraft,
    LookupResult,
    OCRResult,
    PitchAccentEntry,
    SentenceToken,
    TermEntry,
    apply_bold_span,
    strip_bold_tags,
)
from hiroba.ui.services import (
    UIServices,
    attach_audio_to_anki_note,
    resolve_word_audio_file,
    safe_build_furigana,
    safe_format_frequency_fields,
    safe_format_glossary_html,
    safe_format_pitch_fields,
    safe_parse_pitch_hint,
    summarize_compound_result,
    summarize_entry_text,
)

_CSS_LOADED = False

CARD_TYPE_ITEMS: list[tuple[CardType, str, str]] = [
    (CardType.VOCAB, "词汇", "Lapis 词汇卡 (Vocab)"),
    (CardType.WORD_AND_SENTENCE, "词+句", "Lapis 词+句卡 (Word + Sentence)"),
    (CardType.SENTENCE, "句子", "Lapis 整句卡 (Sentence)"),
    (CardType.CLICK, "点击", "Lapis 点击显示卡 (Click)"),
    (CardType.AUDIO, "音频", "Lapis 听力音频卡 (Audio)"),
]

QUICK_AUDIO_SOURCES: list[tuple[str, str, str]] = [
    ("jpod101", "JPod", "JapanesePod101 真人日语发音"),
    ("voicevox", "VVX", "VOICEVOX 本地语音合成"),
    ("google_tts", "TTS", "Google Translate 日语 TTS"),
]
_CONCRETE_AUDIO_SOURCE_IDS = frozenset(s[0] for s in QUICK_AUDIO_SOURCES)


def load_css() -> None:
    """Load the compact custom CSS stylesheet once per display."""
    global _CSS_LOADED
    if _CSS_LOADED:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    css_path = Path(__file__).with_name("style.css")
    if not css_path.exists():
        return
    provider = Gtk.CssProvider()
    provider.load_from_path(str(css_path))
    Gtk.StyleContext.add_provider_for_display(
        display,
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )
    _CSS_LOADED = True


def _get_text(text_view: Gtk.TextView) -> str:
    buf = text_view.get_buffer()
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)


def _set_text(text_view: Gtk.TextView, text: str) -> None:
    buf = text_view.get_buffer()
    buf.set_text(text or "")


@dataclass
class _InFlightAudioFetch:
    """Tracks an active background word-audio fetch so a fast Add can reuse its result."""

    gen: int
    expr: str
    reading: str
    language: str
    req_source: str
    done: threading.Event = field(default_factory=threading.Event)
    path: Path | None = None
    actual_source: str = ""
    eff_reading: str = ""
    error: Exception | None = None


class MainWindow(Adw.ApplicationWindow):
    """Compact Anki Lapis card creation window (~460x640, min ~380x500)."""

    def __init__(
        self,
        services: UIServices | None = None,
        application: Adw.Application | None = None,
        auto_refresh_anki: bool = True,
    ) -> None:
        super().__init__(application=application)
        load_css()

        self.services = services or UIServices()
        self.config = self.services.config

        # Internal state
        self._furigana_manual = False
        self._updating_furigana = False
        self._reading_auto_filled = False
        self._updating_reading = False
        self._dup_timeout_id: int | None = None
        self._anki_connected = False
        self._anki_version: int | None = None
        self._busy_count = 0

        # Active media & Lapis metadata state
        self._audio_path: str | None = None
        self._audio_attached_source: str | None = None
        self._audio_attached_expr: str = ""
        self._audio_attached_reading: str = ""
        self._recorded_audio_path: str | None = None
        self._last_audio_key: tuple[str, str, str] | None = None
        self._current_audio_source: str = self._default_concrete_audio_source()
        self._audio_source_overridden: bool = False
        self._audio_fetch_gen: int = 0
        self._inflight_audio_fetch: _InFlightAudioFetch | None = None
        self._audio_cleared_by_user: bool = False
        self._recording_session: Any | None = None
        self._picture_path: str | None = None
        self._pitch_position_html: str = ""
        self._pitch_categories: str = ""
        self._updating_pitch: bool = False
        self._pitch_is_verb_or_adj: bool = False
        self._frequency_html: str = ""
        self._freq_sort: str = ""
        self._duplicate_note_ids: list[int] = []
        self._duplicate_allow_auto: bool = False
        self._last_dup_dialog: Any | None = None
        self._last_lookup: LookupResult | None = None
        self._sentence_tokens: list[SentenceToken] = []
        self._token_buttons: list[Gtk.Button | None] = []
        self._selected_token_range: tuple[int, int] | None = None
        self._updating_sentence: bool = False
        self._sentence_token_timeout_id: int | None = None
        self._language_mode: str = "ja"  # "ja" | "en"
        self._settings_window: Any | None = None
        self._destroyed: bool = False
        self._anki_poll_interval_sec: int = 4
        self._anki_poll_timeout_id: int | None = None
        self._anki_poll_in_flight: bool = False
        self._anki_decks_loaded: bool = False

        # Window geometry & styling
        self.set_title("Hiroba")
        self.add_css_class("lapis-main-window")
        self.set_size_request(380, 500)
        self.set_default_size(
            max(380, int(self.config.window_width or 460)),
            max(500, int(self.config.window_height or 640)),
        )

        self._build_ui()
        self._setup_shortcuts()
        self._apply_initial_config()

        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        if auto_refresh_anki and self.services.anki is not None:
            self.connect("notify::visible", self._on_window_visibility_or_focus)
            self.connect("notify::is-active", self._on_window_visibility_or_focus)
            self.refresh_anki_status()
            self._start_anki_status_polling()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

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
        self.audio_clear_btn.connect("clicked", lambda *_: self._on_clear_audio_clicked())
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

    def _setup_shortcuts(self) -> None:
        self._shortcut_controller: Gtk.ShortcutController | None = None
        self.reload_shortcuts()

    def reload_shortcuts(self) -> None:
        """Bind or rebind in-window keyboard shortcuts from self.config."""
        from hiroba.hotkeys import format_accel_human

        if self._shortcut_controller is not None:
            self.remove_controller(self._shortcut_controller)
            self._shortcut_controller = None

        controller = Gtk.ShortcutController()
        controller.set_scope(Gtk.ShortcutScope.MANAGED)

        def _clear_with_toast() -> None:
            self.clear_fields()
            self.show_toast("已清空当前卡片")

        bindings: list[tuple[str, Callable[[], Any]]] = [
            (self.config.shortcut_clear, _clear_with_toast),
            (self.config.shortcut_add_note, self.trigger_add_to_anki),
            ("<Control>KP_Enter", self.trigger_add_to_anki),
            (self.config.shortcut_focus_expr, self.focus_expression),
            (self.config.shortcut_llm_analyze, self.trigger_llm_analyze),
            (self.config.shortcut_ocr_screenshot, self.trigger_screenshot_ocr),
            (self.config.shortcut_ocr_clipboard, self.trigger_clipboard_ocr),
            (self.config.shortcut_clipboard_text, self.trigger_clipboard_text_capture),
            ("<Control><Shift>l", self.open_logs),
            ("<Control>q", self._trigger_quit),
        ]
        for accel, callback in bindings:
            raw = (accel or "").strip()
            if not raw:
                continue
            trigger = Gtk.ShortcutTrigger.parse_string(raw)
            if trigger is None:
                continue
            action = Gtk.CallbackAction.new(lambda _w, _a, cb=callback: (cb(), True)[1])
            controller.add_shortcut(Gtk.Shortcut.new(trigger, action))

        self._shortcut_controller = controller
        self.add_controller(controller)

        # Keep button tooltips synchronized with current shortcuts
        clear_hint = format_accel_human(self.config.shortcut_clear)
        add_hint = format_accel_human(self.config.shortcut_add_note)
        llm_hint = format_accel_human(self.config.shortcut_llm_analyze)
        ocr_s_hint = format_accel_human(self.config.shortcut_ocr_screenshot)
        ocr_c_hint = format_accel_human(self.config.shortcut_ocr_clipboard)
        if hasattr(self, "clear_btn"):
            self.clear_btn.set_tooltip_text(f"清空所有字段 ({clear_hint})")
        if hasattr(self, "add_btn"):
            self.add_btn.set_tooltip_text(f"添加到 Anki ({add_hint})")
        if hasattr(self, "ai_btn"):
            self.ai_btn.set_tooltip_text(f"使用 LLM 补全读音与释义 ({llm_hint})")
        if hasattr(self, "screenshot_ocr_btn"):
            self.screenshot_ocr_btn.set_tooltip_text(f"区域截图 OCR 取词/取句 ({ocr_s_hint})")
        if hasattr(self, "clipboard_ocr_btn"):
            self.clipboard_ocr_btn.set_tooltip_text(f"剪贴板图片 OCR ({ocr_c_hint})")

    def _apply_initial_config(self) -> None:
        try:
            default_ct = CardType(self.config.default_card_type)
        except ValueError:
            default_ct = CardType.VOCAB
        self.set_card_type(default_ct)
        self.set_selected_deck(self.config.default_deck or "japanese")
        self.tags_entry.set_text(" ".join(self.config.default_tags or ["hiroba"]))
        self.picture_attach_check.set_active(bool(self.config.ocr_attach_screenshot))

    def _trigger_quit(self) -> None:
        app = self.get_application()
        if app is not None and hasattr(app, "quit_app"):
            app.quit_app()  # type: ignore[attr-defined]
        else:
            self.close()

    def destroy(self) -> None:
        self._on_destroy()
        super().destroy()

    def _on_destroy(self, *_args: Any) -> None:
        self._destroyed = True
        self._stop_anki_status_polling()
        if self._dup_timeout_id is not None:
            GLib.source_remove(self._dup_timeout_id)
            self._dup_timeout_id = None
        if self._sentence_token_timeout_id is not None:
            GLib.source_remove(self._sentence_token_timeout_id)
            self._sentence_token_timeout_id = None

    def _on_close_request(self, *_args: Any) -> bool:
        if self._dup_timeout_id is not None:
            GLib.source_remove(self._dup_timeout_id)
            self._dup_timeout_id = None
        if self._recording_session is not None:
            try:
                self._recording_session.stop()
            except Exception:
                pass
            self._recording_session = None

        w = self.get_width()
        h = self.get_height()
        if w >= 320 and h >= 400:
            self.config.window_width = w
            self.config.window_height = h
            try:
                self.config.save()
            except Exception:
                pass
        return False

    # ------------------------------------------------------------------
    # State Helpers & Public API
    # ------------------------------------------------------------------

    def focus_expression(self) -> None:
        self.expression_entry.grab_focus()
        self.expression_entry.select_region(0, -1)

    def show_toast(self, message: str, timeout: int = 3) -> None:
        toast = Adw.Toast.new(message)
        toast.set_timeout(timeout)
        self.toast_overlay.add_toast(toast)

    def _set_busy(self, busy: bool, message: str | None = None) -> None:
        self._busy_count = max(0, self._busy_count + (1 if busy else -1))
        active = self._busy_count > 0
        self.spinner.set_visible(active)
        if message is not None:
            self.status_label.set_text(message)
        elif not active:
            self.status_label.set_text("就绪")

    def get_card_type(self) -> CardType:
        active = self.card_type_group.get_active_name() or CardType.VOCAB.value
        try:
            return CardType(active)
        except ValueError:
            return CardType.VOCAB

    def set_card_type(self, card_type: CardType | str) -> None:
        value = card_type.value if isinstance(card_type, CardType) else str(card_type)
        self.card_type_group.set_active_name(value)

    def get_selected_deck(self) -> str:
        idx = self.deck_dropdown.get_selected()
        if idx != Gtk.INVALID_LIST_POSITION and idx < self.deck_model.get_n_items():
            item = self.deck_model.get_string(idx)
            if item:
                return item
        return self.config.default_deck or "japanese"

    def set_selected_deck(self, deck_name: str) -> None:
        target = (deck_name or "").strip() or "japanese"
        for i in range(self.deck_model.get_n_items()):
            if self.deck_model.get_string(i) == target:
                self.deck_dropdown.set_selected(i)
                return
        self.deck_model.append(target)
        self.deck_dropdown.set_selected(self.deck_model.get_n_items() - 1)

    def update_decks(self, decks: list[str]) -> None:
        current = self.get_selected_deck()
        preferred = current or self.config.default_deck or "japanese"
        names = [d for d in decks if d]
        if preferred not in names:
            names.insert(0, preferred)
        self.deck_model.splice(0, self.deck_model.get_n_items(), names)
        self.set_selected_deck(preferred)

    def set_anki_status(self, connected: bool, version: int | None = None, detail: str = "") -> None:
        self._anki_connected = connected
        self._anki_version = version
        self.anki_status_dot.remove_css_class("status-dot-ok")
        self.anki_status_dot.remove_css_class("status-dot-err")
        if connected:
            self.anki_status_dot.add_css_class("status-dot-ok")
            ver_txt = f"v{version}" if version is not None else "已连接"
            self.anki_status_label.set_text("Anki")
            tip = f"AnkiConnect {ver_txt} · 牌组: {self.get_selected_deck()}"
            if detail:
                tip = f"{tip} ({detail})"
            self.anki_status_btn.set_tooltip_text(tip)
        else:
            self.anki_status_dot.add_css_class("status-dot-err")
            self.anki_status_label.set_text("离线")
            tip = "AnkiConnect 未连接（点击重试）"
            if detail:
                tip = f"{tip}: {detail}"
            self.anki_status_btn.set_tooltip_text(tip)

    # ------------------------------------------------------------------
    # Auto-Furigana & Debounced Duplicate Check
    # ------------------------------------------------------------------

    def _active_model_name(self) -> str:
        if self._language_mode == "en":
            return (self.config.english_model or "Hiroba English").strip()
        return (self.config.default_model or "Lapis").strip()

    def get_language_mode(self) -> str:
        return self._language_mode

    def set_language_mode(self, lang: str, *, sync_deck: bool = True) -> None:
        """Switch UI, placeholders, deck, and note model between Japanese ('ja') and English ('en')."""
        target = "en" if lang == "en" else "ja"
        changed = target != self._language_mode
        self._language_mode = target
        is_en = target == "en"

        self.lang_mode_btn.set_label("英文" if is_en else "日语")
        if is_en:
            self.expression_entry.set_placeholder_text("输入英文单词、短语或句子，如 ephemeral")
            self.reading_entry.set_placeholder_text("IPA 音标，如 /ɪˈfemərəl/")
        else:
            self.expression_entry.set_placeholder_text("输入日语单词、复合词或整句，如 中国人")
            self.reading_entry.set_placeholder_text("读音 / 假名，如 ちゅうごくじん")

        self.furigana_entry.set_visible(not is_en)
        self.reset_furigana_btn.set_visible((not is_en) and self._furigana_manual)
        self.pitch_entry.set_visible(not is_en)
        self.sentence_furigana_entry.set_visible(not is_en)
        self.pos_entry.set_visible(is_en)
        self.sentence_translation_entry.set_visible(is_en)
        if is_en:
            self.pitch_badge.set_visible(False)

        if sync_deck and changed:
            target_deck = (
                (self.config.english_deck or "english")
                if is_en
                else (self.config.default_deck or "japanese")
            )
            self.set_selected_deck(target_deck)

        if changed:
            self._sync_audio_source_button()
            self._schedule_duplicate_check()

    def _auto_switch_language(self, text: str) -> str:
        """Automatically switch JA/EN mode based on ``text`` when auto_detect_language is enabled."""
        if not getattr(self.config, "auto_detect_language", True):
            return self._language_mode
        from hiroba.language import detect_language

        detected = detect_language(text, default="en" if self._language_mode == "en" else "ja")
        if detected != self._language_mode:
            self.set_language_mode(detected, sync_deck=True)
        return self._language_mode

    def _on_expression_changed(self, _entry: Gtk.Entry) -> None:
        expr = self.expression_entry.get_text().strip()
        if self._audio_attached_expr and expr != self._audio_attached_expr:
            if self._current_audio_source != "local":
                self.set_audio_attachment(None)
        if self._inflight_audio_fetch is not None and self._inflight_audio_fetch.expr != expr:
            self._audio_fetch_gen += 1
            self._inflight_audio_fetch = None
        self._audio_cleared_by_user = False
        if not expr:
            self._furigana_manual = False
            self.reset_furigana_btn.set_visible(False)
            self.dup_badge.set_visible(False)
        else:
            self._auto_switch_language(expr)
        if self._language_mode == "ja":
            self._sync_auto_furigana()
        self._schedule_duplicate_check()

    def _on_reading_changed(self, _entry: Gtk.Entry) -> None:
        if not self._updating_reading:
            self._reading_auto_filled = False
        self._sync_auto_furigana()
        if self.pitch_entry.get_text().strip():
            self._sync_pitch_from_entry()

    def _on_pitch_changed(self, _entry: Gtk.Entry) -> None:
        if self._updating_pitch:
            return
        self._sync_pitch_from_entry()

    def _sync_pitch_from_entry(self) -> None:
        raw = self.pitch_entry.get_text().strip()
        if not raw:
            self._pitch_position_html = ""
            self._pitch_categories = ""
            self.pitch_badge.set_visible(False)
            return
        reading = self.reading_entry.get_text().strip()
        entries = safe_parse_pitch_hint(
            raw,
            reading=reading,
            source="manual",
            is_verb_or_adj=self._pitch_is_verb_or_adj,
        )
        if not entries:
            self._pitch_position_html = ""
            self._pitch_categories = ""
            self.pitch_badge.set_visible(False)
            return
        self._set_pitch_entries(
            entries,
            reading,
            is_verb_or_adj=self._pitch_is_verb_or_adj,
            update_entry=False,
        )

    def _set_pitch_entries(
        self,
        pitches: list[PitchAccentEntry],
        reading: str,
        *,
        is_verb_or_adj: bool = False,
        update_entry: bool = True,
    ) -> None:
        self._pitch_is_verb_or_adj = is_verb_or_adj
        self._pitch_position_html, self._pitch_categories = safe_format_pitch_fields(
            pitches, reading, is_verb_or_adj=is_verb_or_adj
        )
        unique_positions: list[int] = []
        for p in pitches:
            if p.position >= 0 and p.position not in unique_positions:
                unique_positions.append(p.position)

        if update_entry:
            self._updating_pitch = True
            try:
                self.pitch_entry.set_text(", ".join(str(pos) for pos in unique_positions[:4]))
            finally:
                self._updating_pitch = False

        if unique_positions:
            pos_str = "/".join(f"[{pos}]" for pos in unique_positions[:3])
            self.pitch_badge.set_text(f"音调 {pos_str}")
            self.pitch_badge.set_tooltip_text(f"Lapis PitchPosition: {pos_str}")
            self.pitch_badge.set_visible(True)
        else:
            self.pitch_badge.set_visible(False)

    def _set_reading_programmatic(self, value: str, auto: bool = True) -> None:
        self._updating_reading = True
        try:
            self.reading_entry.set_text(value)
        finally:
            self._updating_reading = False
        self._reading_auto_filled = auto

    def _on_furigana_changed(self, _entry: Gtk.Entry) -> None:
        if self._updating_furigana:
            return
        expr = self.expression_entry.get_text().strip()
        reading = self.reading_entry.get_text().strip()
        expected = safe_build_furigana(expr, reading)
        current = self.furigana_entry.get_text().strip()
        self._furigana_manual = bool(current) and current != expected
        self.reset_furigana_btn.set_visible(self._furigana_manual)

    def _sync_auto_furigana(self) -> None:
        if self._furigana_manual:
            return
        expr = self.expression_entry.get_text().strip()
        reading = self.reading_entry.get_text().strip()
        generated = safe_build_furigana(expr, reading) if expr else ""
        self._set_furigana_programmatic(generated, manual=False)

    def _set_furigana_programmatic(self, value: str, manual: bool = False) -> None:
        self._updating_furigana = True
        try:
            self.furigana_entry.set_text(value)
        finally:
            self._updating_furigana = False
        self._furigana_manual = manual
        self.reset_furigana_btn.set_visible(manual)

    def reset_auto_furigana(self) -> None:
        self._furigana_manual = False
        self.reset_furigana_btn.set_visible(False)
        self._sync_auto_furigana()

    def _schedule_duplicate_check(self) -> None:
        if self._dup_timeout_id is not None:
            GLib.source_remove(self._dup_timeout_id)
            self._dup_timeout_id = None
        self._duplicate_note_ids = []
        self._duplicate_allow_auto = False
        expr = self.expression_entry.get_text().strip()
        if not expr or self.services.anki is None:
            self.dup_badge.set_visible(False)
            return

        def _fire() -> bool:
            self._dup_timeout_id = None
            self.check_duplicate_async(expr)
            return False

        self._dup_timeout_id = GLib.timeout_add(350, _fire)

    def check_duplicate_async(self, expression: str | None = None) -> None:
        from hiroba.anki.client import classify_duplicate_notes

        expr = (expression if expression is not None else self.expression_entry.get_text()).strip()
        anki = self.services.anki
        if not expr or anki is None:
            self._duplicate_note_ids = []
            self._duplicate_allow_auto = False
            self.dup_badge.set_visible(False)
            return

        deck = self.get_selected_deck()
        model = self._active_model_name()
        cur_pos = self.pos_entry.get_text().strip() if self._language_mode == "en" else ""
        cur_reading = self.reading_entry.get_text().strip() if self._language_mode == "ja" else ""

        def _work() -> dict[str, Any]:
            note_ids = anki.find_duplicates(expr, deck_name=deck, model_name=model)
            if not note_ids:
                return classify_duplicate_notes([], None)
            infos = None
            if hasattr(anki, "notes_info"):
                try:
                    infos = anki.notes_info(note_ids)
                except Exception:
                    infos = None
            return classify_duplicate_notes(
                note_ids,
                infos,
                current_pos=cur_pos,
                current_reading=cur_reading,
            )

        def _done(result: dict[str, Any]) -> None:
            if self.expression_entry.get_text().strip() != expr:
                return
            conflict_ids = list(result.get("conflict_ids") or [])
            allow_auto = bool(result.get("allow_auto_duplicate"))
            self._duplicate_note_ids = conflict_ids
            self._duplicate_allow_auto = allow_auto

            if conflict_ids:
                self.dup_badge.remove_css_class("pill-freq")
                self.dup_badge.add_css_class("pill-dup")
                self.dup_badge.set_text(f"⚠ 已存在 ({len(conflict_ids)})")
                self.dup_badge.set_tooltip_text(
                    f"Anki 中已找到 {len(conflict_ids)} 张相同词条卡片（提交时将提示是否强制重复添加）"
                )
                self.dup_badge.set_visible(True)
            elif allow_auto:
                self.dup_badge.remove_css_class("pill-dup")
                self.dup_badge.add_css_class("pill-freq")
                other_pos = result.get("other_pos") or []
                other_readings = result.get("other_readings") or []
                if other_pos:
                    desc = " / ".join(other_pos[:3])
                    self.dup_badge.set_text(f"ℹ 已有异词性 ({desc})")
                    self.dup_badge.set_tooltip_text(
                        f"Anki 中已有「{expr}」的其他词性卡片（{desc}），当前词性不冲突，提交时将自动放行添加"
                    )
                elif other_readings:
                    desc = " / ".join(other_readings[:3])
                    self.dup_badge.set_text(f"ℹ 已有异读 ({desc})")
                    self.dup_badge.set_tooltip_text(
                        f"Anki 中已有「{expr}」的其他读音卡片（{desc}），当前读音不冲突，提交时将自动放行添加"
                    )
                else:
                    self.dup_badge.set_text("ℹ 同形不同义（可添加）")
                    self.dup_badge.set_tooltip_text("当前卡片与已有词条不冲突，提交时将自动放行添加")
                self.dup_badge.set_visible(True)
            else:
                self.dup_badge.set_visible(False)

        def _err(_e: Exception) -> None:
            self._duplicate_note_ids = []
            self._duplicate_allow_auto = False
            self.dup_badge.set_visible(False)

        self.services.run_async(_work, _done, _err)

    # ------------------------------------------------------------------
    # Media Attachments
    # ------------------------------------------------------------------

    def _on_clear_audio_clicked(self) -> None:
        """User explicitly removed the audio attachment via the badge close button."""
        self._audio_fetch_gen += 1
        self._inflight_audio_fetch = None
        self._audio_cleared_by_user = True
        self.set_audio_attachment(None)

    def set_audio_attachment(self, path: str | Path | None) -> None:
        if path is None:
            self._audio_path = None
            self._audio_attached_source = None
            self._audio_attached_expr = ""
            self._audio_attached_reading = ""
            self._last_audio_key = None
            self.audio_badge_box.set_visible(False)
            return
        self._audio_cleared_by_user = False
        p = Path(path)
        self._audio_path = str(p)
        self.audio_badge_label.set_text("♪ 已就绪")
        self.audio_badge_box.set_tooltip_text(p.name)
        self.audio_badge_box.set_visible(True)

    def _attached_audio_matches(self, expr: str, reading: str, target_source: str) -> bool:
        """Return True if the currently attached audio was already fetched for this card & source."""
        if not self._audio_path or not self._audio_attached_source:
            return False
        if not Path(self._audio_path).is_file():
            return False
        source_ok = (
            self._audio_attached_source == target_source
            or (
                target_source == "auto"
                and self._audio_attached_source in (self._current_audio_source, "mdx", "en_dict")
            )
            or (
                self._audio_attached_source == "mdx"
                and not self._audio_source_overridden
            )
        )
        if not source_ok:
            return False
        if self._audio_attached_expr != expr:
            return False
        if reading and self._audio_attached_reading and reading != self._audio_attached_reading:
            return False
        return True

    def _get_enabled_audio_sources(self) -> list[tuple[str, str, str]]:
        """Return enabled audio sources for the active language mode via the decoupled audio catalog."""
        from hiroba.audio.service import get_audio_sources_for_language

        lang = getattr(self, "_language_mode", "ja")
        return [
            (spec.id, spec.short_label, spec.label)
            for spec in get_audio_sources_for_language(lang, self.config)
        ]

    def _build_audio_source_popover(self) -> None:
        self._audio_source_popover = Gtk.Popover()
        self._audio_source_popover_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._audio_source_popover_box.set_margin_top(4)
        self._audio_source_popover_box.set_margin_bottom(4)
        self._audio_source_popover_box.set_margin_start(4)
        self._audio_source_popover_box.set_margin_end(4)
        self._audio_source_popover.set_child(self._audio_source_popover_box)
        self.audio_source_btn.set_popover(self._audio_source_popover)
        self._audio_source_checks: dict[str, Gtk.Image] = {}
        self._sync_audio_source_button()

    def _default_concrete_audio_source(self) -> str:
        enabled_list = self._get_enabled_audio_sources()
        enabled_ids = {s[0] for s in enabled_list}
        cfg_src = (self.config.audio_source or "auto").strip().lower()
        if cfg_src in enabled_ids:
            return cfg_src
        if enabled_list:
            return enabled_list[0][0]
        return "none"

    def _sync_audio_source_button(self) -> None:
        from hiroba.audio.service import get_audio_source_spec

        enabled_list = self._get_enabled_audio_sources()
        enabled_ids = {s[0] for s in enabled_list}
        has_local = bool(self._recorded_audio_path) or self._current_audio_source == "local"

        # If current source is not valid for the active language/settings, fall back cleanly
        cur = self._current_audio_source
        if cur == "local":
            pass
        elif cur not in enabled_ids:
            if enabled_list:
                cur = enabled_list[0][0]
                self._current_audio_source = cur
                self._audio_source_overridden = False
            elif has_local:
                cur = "local"
                self._current_audio_source = "local"
            else:
                cur = "none"
                self._current_audio_source = "none"

        # Rebuild popover strictly with active-language enabled sources (+ local recording if present)
        self._clear_box(self._audio_source_popover_box)
        self._audio_source_checks.clear()

        for src_id, _short, full_desc in enabled_list:
            btn = Gtk.Button()
            btn.add_css_class("flat")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            lbl = Gtk.Label(label=full_desc)
            lbl.set_xalign(0.0)
            lbl.set_hexpand(True)
            check = Gtk.Image.new_from_icon_name("object-select-symbolic")
            check.set_visible(src_id == cur)
            self._audio_source_checks[src_id] = check
            row.append(lbl)
            row.append(check)
            btn.set_child(row)
            btn.connect(
                "clicked",
                lambda *_, sid=src_id: (self._audio_source_popover.popdown(), self.set_audio_source(sid)),
            )
            self._audio_source_popover_box.append(btn)

        if has_local:
            local_btn = Gtk.Button()
            local_btn.add_css_class("flat")
            local_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            local_lbl = Gtk.Label(label="本地录音（麦克风录制）")
            local_lbl.set_xalign(0.0)
            local_lbl.set_hexpand(True)
            local_check = Gtk.Image.new_from_icon_name("object-select-symbolic")
            local_check.set_visible(cur == "local")
            self._audio_source_checks["local"] = local_check
            local_row.append(local_lbl)
            local_row.append(local_check)
            local_btn.set_child(local_row)
            local_btn.connect(
                "clicked",
                lambda *_: (self._audio_source_popover.popdown(), self.set_audio_source("local")),
            )
            self._audio_source_popover_box.append(local_btn)

        if not enabled_list and not has_local:
            empty_lbl = Gtk.Label(label="所有在线音源已在设置中关闭")
            empty_lbl.add_css_class("dim-label")
            empty_lbl.set_margin_top(4)
            empty_lbl.set_margin_bottom(4)
            empty_lbl.set_margin_start(6)
            empty_lbl.set_margin_end(6)
            self._audio_source_popover_box.append(empty_lbl)

        spec = get_audio_source_spec(cur, self._language_mode)
        short_lbl = spec.short_label if spec else "音源"
        full_desc = spec.label if spec else "选择音频来源"

        self.audio_source_btn.set_label(short_lbl)
        self.audio_source_btn.set_tooltip_text(f"当前音频来源：{full_desc}（点击切换其他音源）")

    def set_audio_source(self, source_id: str, fetch_and_play: bool = True) -> None:
        """Switch concrete audio source (or local recording) for the current card."""
        if source_id == "local":
            self._current_audio_source = "local"
            self._audio_source_overridden = True
            self._sync_audio_source_button()
            if self._recorded_audio_path and Path(self._recorded_audio_path).is_file():
                self.set_audio_attachment(self._recorded_audio_path)
                if fetch_and_play:
                    self.trigger_play_audio()
            return

        valid_ids = {s[0] for s in self._get_enabled_audio_sources()} | _CONCRETE_AUDIO_SOURCE_IDS
        if source_id not in valid_ids:
            return
        self._current_audio_source = source_id
        self._audio_source_overridden = True
        self._sync_audio_source_button()
        expr = self.expression_entry.get_text().strip()
        reading = self.reading_entry.get_text().strip()
        if fetch_and_play and (expr or reading):
            if self._attached_audio_matches(expr, reading, source_id):
                self.trigger_play_audio()
                return
            self._last_audio_key = None
            self.trigger_fetch_audio(auto_triggered=False, source_override=source_id)

    def set_picture_attachment(self, path: str | Path | None, detail: str = "") -> None:
        if path is None:
            self._picture_path = None
            self.picture_thumb.set_filename(None)
            self.picture_revealer.set_reveal_child(False)
            return
        p = Path(path)
        self._picture_path = str(p)
        if p.exists():
            self.picture_thumb.set_filename(str(p))
        self.picture_info_label.set_text(detail or p.name)
        self.picture_attach_check.set_active(bool(self.config.ocr_attach_screenshot))
        self.picture_revealer.set_reveal_child(True)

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

    # ------------------------------------------------------------------
    # Draft Construction & Clear
    # ------------------------------------------------------------------

    def build_note_draft(self) -> LapisNoteDraft:
        """Build a LapisNoteDraft (Japanese Lapis or Hiroba English) from current widget values."""
        expr = self.expression_entry.get_text().strip()
        reading = self.reading_entry.get_text().strip()
        furigana = "" if self._language_mode == "en" else self.furigana_entry.get_text().strip()
        if self._language_mode == "ja" and not furigana and expr:
            furigana = safe_build_furigana(expr, reading)

        tags = [t for t in self.tags_entry.get_text().split() if t]
        picture_path = (
            self._picture_path
            if (self._picture_path and self.picture_attach_check.get_active())
            else None
        )

        return LapisNoteDraft(
            deck_name=self.get_selected_deck(),
            model_name=self._active_model_name(),
            expression=expr,
            expression_furigana=furigana,
            expression_reading=reading,
            main_definition=_get_text(self.main_def_view).strip(),
            sentence=_get_text(self.sentence_view).strip(),
            sentence_furigana="" if self._language_mode == "en" else self.sentence_furigana_entry.get_text().strip(),
            glossary=_get_text(self.glossary_view).strip(),
            hint=self.hint_entry.get_text().strip(),
            card_type=self.get_card_type(),
            pitch_position="" if self._language_mode == "en" else self._pitch_position_html,
            pitch_categories="" if self._language_mode == "en" else self._pitch_categories,
            frequency=self._frequency_html,
            freq_sort=self._freq_sort,
            misc_info=self.misc_info_entry.get_text().strip(),
            tags=tags,
            language=self._language_mode,
            part_of_speech=self.pos_entry.get_text().strip() if self._language_mode == "en" else "",
            sentence_translation=(
                self.sentence_translation_entry.get_text().strip()
                if self._language_mode == "en"
                else ""
            ),
            expression_audio_path=self._audio_path,
            picture_path=picture_path,
        )

    def _clear_word_fields(self) -> None:
        """Clear word-specific fields while keeping Sentence, Picture, MiscInfo, and Token Chips."""
        self.expression_entry.set_text("")
        self.reading_entry.set_text("")
        self._set_furigana_programmatic("", manual=False)
        self.pos_entry.set_text("")
        _set_text(self.main_def_view, "")
        _set_text(self.glossary_view, "")
        self.hint_entry.set_text("")
        self._duplicate_note_ids = []
        self._duplicate_allow_auto = False

        self._pitch_position_html = ""
        self._pitch_categories = ""
        self._pitch_is_verb_or_adj = False
        self._updating_pitch = True
        try:
            self.pitch_entry.set_text("")
        finally:
            self._updating_pitch = False
        self._frequency_html = ""
        self._freq_sort = ""
        self._last_lookup = None

        self.pitch_badge.set_visible(False)
        self.freq_badge.set_visible(False)
        self.dup_badge.set_visible(False)
        self.lookup_revealer.set_reveal_child(False)
        self._audio_fetch_gen += 1
        self._inflight_audio_fetch = None
        self._audio_cleared_by_user = False
        self.set_audio_attachment(None)
        self._recorded_audio_path = None
        self._audio_source_overridden = False
        self._current_audio_source = self._default_concrete_audio_source()
        self._sync_audio_source_button()

    def clear_fields(self) -> None:
        self._clear_word_fields()
        self._set_sentence_programmatic("")
        self.sentence_furigana_entry.set_text("")
        self.sentence_translation_entry.set_text("")
        self._clear_sentence_tokens()
        self.misc_info_entry.set_text("")
        self.set_picture_attachment(None)
        self.status_label.set_text("已清空")
        self.focus_expression()

    # ------------------------------------------------------------------
    # Applying Results (Yomitan, LLM, OCR, Browser Extension Capture)
    # ------------------------------------------------------------------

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
        if self._language_mode == "en":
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

    # ------------------------------------------------------------------
    # Async Actions
    # ------------------------------------------------------------------

    def _start_anki_status_polling(self) -> None:
        """Periodically probe AnkiConnect so the online/offline indicator tracks Anki lifecycle."""
        if self._anki_poll_timeout_id is not None or self._destroyed:
            return
        self._anki_poll_timeout_id = GLib.timeout_add_seconds(
            max(1, int(self._anki_poll_interval_sec)),
            self._on_anki_poll_tick,
        )

    def _stop_anki_status_polling(self) -> None:
        if self._anki_poll_timeout_id is not None:
            GLib.source_remove(self._anki_poll_timeout_id)
            self._anki_poll_timeout_id = None

    def _on_anki_poll_tick(self) -> bool:
        if self._destroyed:
            self._anki_poll_timeout_id = None
            return False
        # Skip polling while hidden in tray; notify::visible triggers an immediate refresh on show.
        if not self.get_visible():
            return True
        if self.services.anki is not None:
            self.refresh_anki_status(fetch_decks=False, probe_timeout=2.0)
        return True

    def _on_window_visibility_or_focus(self, *_args: Any) -> None:
        if self._destroyed or self.services.anki is None:
            return
        if self.get_visible():
            self.refresh_anki_status(fetch_decks=False, probe_timeout=2.0)

    def refresh_anki_status(
        self,
        *,
        fetch_decks: bool = True,
        probe_timeout: float | None = None,
    ) -> None:
        if self._destroyed:
            return
        anki = self.services.anki
        if anki is None:
            self.set_anki_status(False, detail="未配置客户端")
            return
        if self._anki_poll_in_flight:
            return

        was_connected = self._anki_connected
        need_decks = fetch_decks or (not was_connected) or (not self._anki_decks_loaded)
        self._anki_poll_in_flight = True

        def _work() -> tuple[int, list[str] | None]:
            if probe_timeout is not None:
                try:
                    ver = anki.version(timeout=probe_timeout)
                except TypeError:
                    ver = anki.version()
            else:
                ver = anki.version()
            decks = anki.deck_names() if need_decks else None
            return ver, decks

        def _ok(res: tuple[int, list[str] | None]) -> None:
            self._anki_poll_in_flight = False
            if self._destroyed:
                return
            ver, decks = res
            if decks is not None:
                self._anki_decks_loaded = True
                self.update_decks(decks)
            self.set_anki_status(True, version=ver)
            if fetch_decks or not was_connected:
                self.check_duplicate_async()

        def _err(exc: Exception) -> None:
            self._anki_poll_in_flight = False
            if self._destroyed:
                return
            self.set_anki_status(False, detail=str(exc))

        try:
            self.services.run_async(_work, _ok, _err)
        except Exception:
            self._anki_poll_in_flight = False
            raise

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

        def _work() -> LookupResult:
            return engine.lookup(expr)

        def _ok(result: LookupResult) -> None:
            self._set_busy(False)
            self.apply_lookup_result(result, auto_fill_if_empty=auto_fill_if_empty)

        def _err(exc: Exception) -> None:
            self._set_busy(False, "查词失败")
            self.show_toast(f"查词失败: {exc}")

        self.services.run_async(_work, _ok, _err)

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

        self._set_busy(True, "AI 正在分析...")

        def _work() -> LLMAnalysisResult:
            try:
                return llm.analyze_expression(
                    expression=target_expr,
                    sentence=sentence,
                    reading_hint=reading_hint,
                    is_sentence=is_sentence,
                    language=self._language_mode,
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

        self.services.run_async(_work, _ok, _err)

    def _maybe_auto_fetch_audio(
        self,
        reading_override: str | None = None,
        reset_source_order: bool = False,
    ) -> None:
        """Automatically request audio in background following configured source order."""
        if (self.config.audio_source or "auto") == "none":
            return
        if (self.config.audio_source or "auto") == "auto" and not getattr(
            self.config, "audio_enabled_sources", ["jpod101"]
        ):
            return
        if self.services.audio is None or self._recording_session is not None:
            return
        if self._current_audio_source == "local" and self._audio_path:
            return
        expr = self.expression_entry.get_text().strip()
        reading = (reading_override or self.reading_entry.get_text()).strip()
        if not expr and not reading:
            return
        if reset_source_order:
            self._audio_source_overridden = False
        req_source = (
            self._current_audio_source
            if self._audio_source_overridden
            else (self.config.audio_source or "auto")
        )
        if self._attached_audio_matches(expr, reading, req_source):
            return
        self.trigger_fetch_audio(auto_triggered=True, reading_override=reading)

    def _try_extract_local_mdx_audio(self, expr: str) -> Path | None:
        """Extract word pronunciation directly from sibling ``.mdd`` files (zero network calls)."""
        from hiroba.ui.services import extract_local_mdx_audio

        entries = None
        if (
            self._last_lookup is not None
            and self._last_lookup.exact_entries
            and (self._last_lookup.query or "").strip().lower() == expr.strip().lower()
        ):
            entries = list(self._last_lookup.exact_entries)
        pref_accent = (
            getattr(self.config, "english_accent", "us") if self._language_mode == "en" else ""
        )
        return extract_local_mdx_audio(
            self.services.db,
            self.services.lookup_engine,
            expr,
            entries=entries,
            preferred_accent=pref_accent,
        )

    def trigger_fetch_audio(
        self,
        auto_triggered: bool = False,
        source_override: str | None = None,
        reading_override: str | None = None,
    ) -> None:
        expr = self.expression_entry.get_text().strip()
        reading = (reading_override if reading_override is not None else self.reading_entry.get_text()).strip()
        if not reading and expr and self._last_lookup is not None and self._last_lookup.query == expr:
            reading = (self._last_lookup.suggested_reading or "").strip()
        if not expr and not reading:
            if not auto_triggered:
                self.show_toast("请先输入单词或读音")
            return
        audio = self.services.audio
        if audio is None:
            if not auto_triggered:
                self.show_toast("音频服务未就绪")
            return

        if source_override is not None:
            req_source = source_override
        elif self._current_audio_source == "local":
            if not auto_triggered:
                if self._audio_path and Path(self._audio_path).is_file():
                    self.trigger_play_audio()
                else:
                    self.show_toast("请先点击麦克风录制本地发音，或切换其他音源")
            return
        elif self._audio_source_overridden:
            req_source = self._current_audio_source
        else:
            req_source = (self.config.audio_source or "auto").strip().lower()
            if req_source == "none":
                if auto_triggered:
                    return
                # Manual click when settings disabled auto-fetch still uses the currently shown source
                req_source = self._current_audio_source

        # If the currently attached audio already came from this source for this word, play directly!
        effective_target = (
            source_override
            if source_override is not None
            else (self._current_audio_source if not auto_triggered else req_source)
        )
        if self._attached_audio_matches(expr, reading, effective_target):
            if not auto_triggered:
                logger.debug(
                    "[音频] 复用已拉取音频 (%s): %s -> 直接播放",
                    self._audio_attached_source,
                    Path(self._audio_path).name if self._audio_path else "",
                )
                self.trigger_play_audio()
            return

        if not auto_triggered:
            self._set_busy(True, "正在获取音频...")

        self._audio_cleared_by_user = False
        self._audio_fetch_gen += 1
        fetch_gen = self._audio_fetch_gen
        fetch_lang = self._language_mode
        try_mdx = bool(expr) and (
            req_source == "mdx"
            or (source_override is None and not self._audio_source_overridden)
        )
        entries_snapshot = (
            list(self._last_lookup.exact_entries)
            if (
                self._last_lookup is not None
                and self._last_lookup.exact_entries
                and (self._last_lookup.query or "").strip().lower() == expr.strip().lower()
            )
            else None
        )
        pref_accent = (
            getattr(self.config, "english_accent", "us") if fetch_lang == "en" else ""
        )
        online_req = "auto" if req_source == "mdx" else req_source
        fallback_source = (
            online_req
            if online_req in _CONCRETE_AUDIO_SOURCE_IDS
            else self._current_audio_source
        )
        inflight = _InFlightAudioFetch(
            gen=fetch_gen,
            expr=expr,
            reading=reading,
            language=fetch_lang,
            req_source=req_source,
        )
        self._inflight_audio_fetch = inflight

        def _work() -> tuple[Path, str, str]:
            try:
                p, actual, eff_reading = resolve_word_audio_file(
                    expr,
                    reading=reading,
                    language=fetch_lang,
                    source=req_source,
                    try_mdx=try_mdx,
                    db=self.services.db,
                    lookup_engine=self.services.lookup_engine,
                    audio_service=audio,
                    entries=entries_snapshot,
                    preferred_accent=pref_accent,
                )
                if p is None:
                    raise RuntimeError("未找到可用的音频源")
                actual_src = actual or fallback_source
                inflight.path = p
                inflight.actual_source = actual_src
                inflight.eff_reading = eff_reading
                return p, actual_src, eff_reading
            except Exception as exc:
                inflight.error = exc
                raise
            finally:
                inflight.done.set()

        def _ok(res: tuple[Path, str, str]) -> None:
            from hiroba.audio.service import get_audio_source_spec

            if self._inflight_audio_fetch is inflight:
                self._inflight_audio_fetch = None
            path, actual_source, eff_reading = res
            if not auto_triggered:
                self._set_busy(False)
            if fetch_gen != self._audio_fetch_gen or self._destroyed:
                return
            cur_expr = self.expression_entry.get_text().strip()
            if expr and cur_expr != expr:
                return
            enabled_ids = {s[0] for s in self._get_enabled_audio_sources()}
            if actual_source in enabled_ids or actual_source in _CONCRETE_AUDIO_SOURCE_IDS:
                self._current_audio_source = actual_source
                self._sync_audio_source_button()
            else:
                spec = get_audio_source_spec(actual_source, self._language_mode)
                if spec is not None:
                    self.audio_source_btn.set_label(spec.short_label)
                    self.audio_source_btn.set_tooltip_text(f"当前音频来源：{spec.label}")
            self._audio_attached_source = actual_source or self._current_audio_source
            self._audio_attached_expr = expr
            self._audio_attached_reading = eff_reading
            self._last_audio_key = (expr, eff_reading, self._current_audio_source)
            self.set_audio_attachment(path)
            if not auto_triggered:
                self.trigger_play_audio()
            elif self.config.audio_auto_play_on_fetch:
                self.trigger_play_audio()

        def _err(exc: Exception) -> None:
            if self._inflight_audio_fetch is inflight:
                self._inflight_audio_fetch = None
            if not auto_triggered:
                self._set_busy(False, "音频获取失败")
                if fetch_gen == self._audio_fetch_gen and not self._destroyed:
                    self.show_toast(f"音频获取失败: {exc}")

        self.services.run_async(_work, _ok, _err)

    def trigger_play_audio(self) -> None:
        if not self._audio_path:
            return
        audio = self.services.audio
        if audio is None:
            return
        try:
            audio.play_audio(self._audio_path)
        except Exception as exc:  # noqa: BLE001
            self.show_toast(f"播放失败: {exc}")

    def _on_record_toggled(self, btn: Gtk.ToggleButton) -> None:
        audio = self.services.audio
        if audio is None:
            btn.set_active(False)
            self.show_toast("音频服务未就绪")
            return

        if btn.get_active():
            try:
                self._recording_session = audio.start_recording()
                self._current_audio_source = "local"
                self._audio_source_overridden = True
                self._sync_audio_source_button()
                btn.set_icon_name("media-playback-stop-symbolic")
                btn.add_css_class("recording-active")
                self.audio_badge_label.set_text("● 录音中")
                self.audio_badge_box.set_visible(True)
                self.status_label.set_text("正在录音，再次点击停止...")
            except Exception as exc:  # noqa: BLE001
                btn.set_active(False)
                self.show_toast(f"无法开始录音: {exc}")
        else:
            btn.set_icon_name("audio-input-microphone-symbolic")
            btn.remove_css_class("recording-active")
            session = self._recording_session
            self._recording_session = None
            if session is not None:
                try:
                    recorded_path = session.stop()
                    self._recorded_audio_path = str(recorded_path)
                    self._current_audio_source = "local"
                    self._audio_source_overridden = True
                    self.set_audio_attachment(recorded_path)
                    self._sync_audio_source_button()
                    self.status_label.set_text("录音完成")
                    self.show_toast("自定义发音已录制")
                except Exception as exc:  # noqa: BLE001
                    self.show_toast(f"停止录音失败: {exc}")

    def trigger_screenshot_ocr(self) -> None:
        self._set_busy(True, "请选择截图区域...")

        def _work() -> OCRResult:
            img_path = self.services.ocr_capture_fn()
            return self.services.ocr_run_fn(img_path, self.config, None)

        def _ok(result: OCRResult) -> None:
            self._set_busy(False)
            self.apply_ocr_result(result)

        def _err(exc: Exception) -> None:
            self._set_busy(False, "截图 OCR 取消或失败")
            self.show_toast(f"截图 OCR 失败: {exc}")

        self.services.run_async(_work, _ok, _err)

    def trigger_clipboard_ocr(self) -> None:
        self._set_busy(True, "正在读取剪贴板图片...")

        def _work() -> OCRResult | None:
            img_path = self.services.ocr_clipboard_fn()
            if img_path is None:
                return None
            return self.services.ocr_run_fn(img_path, self.config, None)

        def _ok(result: OCRResult | None) -> None:
            self._set_busy(False)
            if result is None:
                self.show_toast("剪贴板中没有图片")
                return
            self.apply_ocr_result(result)

        def _err(exc: Exception) -> None:
            self._set_busy(False, "剪贴板 OCR 失败")
            self.show_toast(f"剪贴板 OCR 失败: {exc}")

        self.services.run_async(_work, _ok, _err)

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

        self.services.run_async(_work, _ok, _err)

    def trigger_add_to_anki(self, *, force_duplicate: bool = False) -> None:
        draft = self.build_note_draft()
        if not draft.expression and draft.sentence and draft.card_type == CardType.SENTENCE:
            draft.expression = strip_bold_tags(draft.sentence)
        if not draft.sentence and draft.expression and draft.card_type == CardType.SENTENCE:
            draft.sentence = draft.expression
        if not draft.expression:
            self.show_toast("请先填写单词或句子")
            self.focus_expression()
            return

        anki = self.services.anki
        if anki is None:
            self.show_toast("AnkiConnect 客户端未初始化")
            return

        if not force_duplicate and self._duplicate_note_ids:
            self._prompt_force_duplicate(draft, count=len(self._duplicate_note_ids))
            return

        effective_allow_dup = bool(force_duplicate or self._duplicate_allow_auto)
        self._submit_draft_to_anki(draft, allow_duplicate=effective_allow_dup)

    def _capture_pending_audio_context(self, draft: LapisNoteDraft) -> dict[str, Any]:
        """Snapshot audio-fetch state before submission clears the form."""
        expr = (draft.expression or "").strip()
        reading = (draft.expression_reading or "").strip()
        inflight = self._inflight_audio_fetch
        if inflight is not None:
            same_lang = inflight.language == draft.language
            same_target = (
                (bool(expr) and inflight.expr == expr)
                or (not expr and bool(reading) and inflight.reading == reading)
            )
            if not (same_lang and same_target):
                inflight = None

        req_source = (
            self._current_audio_source
            if self._audio_source_overridden
            else (self.config.audio_source or "auto").strip().lower()
        )
        entries_snapshot = (
            list(self._last_lookup.exact_entries)
            if (
                self._last_lookup is not None
                and self._last_lookup.exact_entries
                and expr
                and (self._last_lookup.query or "").strip().lower() == expr.lower()
            )
            else None
        )
        return {
            "inflight": inflight,
            "cleared_by_user": bool(self._audio_cleared_by_user),
            "req_source": req_source,
            "source_overridden": bool(self._audio_source_overridden),
            "entries": entries_snapshot,
            "preferred_accent": (
                getattr(self.config, "english_accent", "us") if draft.language == "en" else ""
            ),
        }

    def _submit_draft_to_anki(self, draft: LapisNoteDraft, *, allow_duplicate: bool = False) -> None:
        anki = self.services.anki
        if anki is None:
            self.show_toast("AnkiConnect 客户端未初始化")
            return

        # If audio finished loading while e.g. a duplicate dialog was open, attach it right away.
        if (
            not draft.expression_audio_path
            and not self._audio_cleared_by_user
            and self._audio_path
            and Path(self._audio_path).is_file()
            and (not self._audio_attached_expr or self._audio_attached_expr == draft.expression)
        ):
            draft.expression_audio_path = self._audio_path

        pending_audio_ctx = self._capture_pending_audio_context(draft)

        self.add_btn.set_sensitive(False)
        self._set_busy(True, "正在添加到 Anki...")

        def _work() -> int:
            return anki.add_lapis_note(draft, allow_duplicate=allow_duplicate)

        def _ok(note_id: int) -> None:
            self.add_btn.set_sensitive(True)
            if not self._anki_connected:
                self.set_anki_status(True, version=self._anki_version)
            self._set_busy(False, f"已添加 #{note_id}")
            self.show_toast(f"✓ 已添加到 Anki (#{note_id})")
            if self.keep_sentence_btn.get_active() and _get_text(self.sentence_view).strip():
                plain_sent = strip_bold_tags(_get_text(self.sentence_view))
                self._clear_word_fields()
                self._set_sentence_programmatic(plain_sent)
                self._sync_sentence_furigana(plain_sent)
                self._set_active_token_range(None)
                self.status_label.set_text(f"已添加 #{note_id}（已保留例句，可继续点选下一个词）")
            else:
                self.clear_fields()
            self._maybe_post_add_audio(note_id, draft, pending_audio_ctx)
            self._maybe_post_add_llm_pitch(note_id, draft)
            self._maybe_post_add_llm_sentence_translation(note_id, draft)

        def _err(exc: Exception) -> None:
            self.add_btn.set_sensitive(True)
            msg = str(exc)
            if not allow_duplicate and "duplicate" in msg.lower():
                self._set_busy(False, "检测到重复词条")
                self._prompt_force_duplicate(draft, reason=msg)
                return
            low_msg = msg.lower()
            if any(k in low_msg for k in ("failed to connect", "connection refused", "timed out")):
                self.set_anki_status(False, detail=msg)
            self._set_busy(False, "添加失败")
            self.show_toast(f"添加失败: {msg}", timeout=5)

        self.services.run_async(_work, _ok, _err)

    def _maybe_post_add_audio(
        self,
        note_id: int,
        draft: LapisNoteDraft,
        ctx: dict[str, Any] | None = None,
    ) -> None:
        """Asynchronously wait for or fetch word audio and patch the newly added Anki note."""
        if draft.expression_audio_path or (draft.expression_audio or "").strip():
            return

        info = ctx or {}
        if info.get("cleared_by_user"):
            return

        inflight: _InFlightAudioFetch | None = info.get("inflight")
        req_source = str(info.get("req_source") or (self.config.audio_source or "auto")).strip().lower()
        source_overridden = bool(info.get("source_overridden", False))
        if req_source == "local":
            return

        expr = (draft.expression or "").strip()
        reading = (draft.expression_reading or "").strip()
        if not expr and not reading:
            return

        # Skip pure sentence cards unless an explicit audio fetch was already running for it
        if inflight is None and (
            draft.card_type == CardType.SENTENCE or (expr and self._is_sentence_text(expr))
        ):
            return

        cfg_source = (self.config.audio_source or "auto").strip().lower()
        auto_disabled = (cfg_source == "none") or (
            cfg_source == "auto" and not getattr(self.config, "audio_enabled_sources", ["jpod101"])
        )
        if auto_disabled and inflight is None and not source_overridden:
            return

        anki = self.services.anki
        if anki is None:
            return
        if not hasattr(anki, "store_media_file_from_path") or not hasattr(anki, "update_note_fields"):
            return

        audio_service = self.services.audio
        db = self.services.db
        lookup_engine = self.services.lookup_engine
        if inflight is None and audio_service is None and db is None:
            return

        entries_snapshot = info.get("entries")
        pref_accent = str(info.get("preferred_accent") or "")
        try_mdx = bool(expr) and (req_source == "mdx" or not source_overridden)

        def _work() -> tuple[str, str, str] | None:
            audio_path: Path | None = None
            actual_source = ""
            if inflight is not None:
                inflight.done.wait(timeout=30.0)
                if inflight.path is not None and Path(inflight.path).is_file():
                    audio_path = Path(inflight.path)
                    actual_source = inflight.actual_source

            if audio_path is None:
                resolved, src, _eff_r = resolve_word_audio_file(
                    expr,
                    reading=reading,
                    language=draft.language,
                    source=req_source if req_source != "none" else "auto",
                    try_mdx=try_mdx,
                    db=db,
                    lookup_engine=lookup_engine,
                    audio_service=audio_service,
                    entries=entries_snapshot,
                    preferred_accent=pref_accent,
                )
                if resolved is not None and Path(resolved).is_file():
                    audio_path = Path(resolved)
                    actual_source = src

            if audio_path is None:
                return None

            attached = attach_audio_to_anki_note(
                anki,
                note_id,
                audio_path,
                model_name=draft.model_name,
                language=draft.language,
            )
            if attached is None:
                return None
            audio_field, stored = attached
            return audio_field, stored, actual_source

        def _ok(res: tuple[str, str, str] | None) -> None:
            if not res:
                return
            audio_field, stored, actual_source = res
            logger.info(
                "[音频补充] 已为卡片 #%d (%s) 回写音频: %s=[sound:%s] (%s)",
                note_id,
                expr or reading,
                audio_field,
                stored,
                actual_source or "audio",
            )
            if not self._destroyed:
                self.show_toast(f"✓ 已为「{expr or reading}」自动补充发音")

        def _err(exc: Exception) -> None:
            logger.warning("[音频补充] 卡片 #%d (%s) 音频获取或回写失败: %s", note_id, expr or reading, exc)

        self.services.run_async(_work, _ok, _err)

    def _is_llm_configured(self) -> bool:
        if (self.config.llm_api_key or "").strip():
            return True
        base = (self.config.llm_base_url or "").strip().lower()
        return any(h in base for h in ("127.0.0.1", "localhost", "::1"))

    def _maybe_post_add_llm_pitch(self, note_id: int, draft: LapisNoteDraft) -> None:
        """Asynchronously analyze Japanese word pitch via LLM and patch the newly added Anki note."""
        if not getattr(self.config, "llm_auto_pitch_after_add", False):
            return
        if draft.language != "ja":
            return
        if draft.card_type == CardType.SENTENCE:
            return
        expr = (draft.expression or "").strip()
        if not expr or self._is_sentence_text(expr):
            return
        if (draft.pitch_position or "").strip():
            return

        llm = self.services.llm
        anki = self.services.anki
        if llm is None or anki is None:
            return
        if not hasattr(llm, "analyze_pitch") or not hasattr(anki, "update_note_fields"):
            return
        if not self._is_llm_configured():
            return

        reading = (draft.expression_reading or "").strip()
        plain_sent = strip_bold_tags(draft.sentence or "").strip()

        def _work() -> tuple[str, str, str] | None:
            hint, is_va = llm.analyze_pitch(
                expr,
                reading=reading,
                sentence=plain_sent,
            )
            entries = safe_parse_pitch_hint(
                hint,
                reading=reading,
                source="AI",
                is_verb_or_adj=is_va,
            )
            if not entries:
                return None
            pitch_html, pitch_cat = safe_format_pitch_fields(
                entries,
                reading,
                is_verb_or_adj=is_va,
            )
            if not pitch_html:
                return None
            anki.update_note_fields(
                note_id,
                {
                    "PitchPosition": pitch_html,
                    "PitchCategories": pitch_cat,
                },
                model_name=draft.model_name,
            )
            pos_str = "/".join(f"[{p.position}]" for p in entries[:3])
            return pos_str, pitch_html, pitch_cat

        def _ok(res: tuple[str, str, str] | None) -> None:
            if not res:
                return
            pos_str, pitch_html, pitch_cat = res
            logger.info(
                "[声调补充] 已为卡片 #%d (%s) 回写声调: PitchPosition=%s, PitchCategories=%s",
                note_id,
                expr,
                pitch_html,
                pitch_cat,
            )
            self.show_toast(f"✓ 已为「{expr}」自动补充声调 {pos_str}")

        def _err(exc: Exception) -> None:
            logger.warning("[声调补充] 卡片 #%d (%s) 声调分析或回写失败: %s", note_id, expr, exc)

        self.services.run_async(_work, _ok, _err)

    def _maybe_post_add_llm_sentence_translation(self, note_id: int, draft: LapisNoteDraft) -> None:
        """Asynchronously translate a whole-sentence card (no target word selected) and patch Anki."""
        if not getattr(self.config, "llm_auto_translate_sentence_after_add", False):
            return
        if draft.card_type != CardType.SENTENCE:
            return

        raw_sent = (draft.sentence or "").strip()
        if not raw_sent:
            return
        # If the sentence has a bolded target word or a distinct expression was chosen, skip
        if "<b>" in raw_sent.lower():
            return
        plain_sent = strip_bold_tags(raw_sent).strip()
        expr_plain = strip_bold_tags(draft.expression or "").strip()
        if expr_plain and expr_plain != plain_sent:
            return

        # Skip if translation / definition is already provided
        if draft.language == "en":
            if (draft.sentence_translation or "").strip() or (draft.main_definition or "").strip():
                return
        else:
            if (draft.main_definition or "").strip():
                return

        llm = self.services.llm
        anki = self.services.anki
        if llm is None or anki is None:
            return
        if not hasattr(llm, "translate_sentence") or not hasattr(anki, "update_note_fields"):
            return
        if not self._is_llm_configured():
            return

        from hiroba.models import text_to_anki_html

        def _work() -> tuple[str, str] | None:
            translation = llm.translate_sentence(
                plain_sent,
                language=draft.language,
            )
            tr = (translation or "").strip()
            if not tr:
                return None

            model_low = (draft.model_name or "").strip().lower()
            if draft.language == "en" and model_low == "basic":
                target_field = "Back"
            elif draft.language == "en" and model_low != "lapis":
                target_field = "SentenceTranslation"
            else:
                target_field = "MainDefinition"

            anki.update_note_fields(
                note_id,
                {target_field: text_to_anki_html(tr)},
                model_name=draft.model_name,
            )
            return target_field, tr

        def _ok(res: tuple[str, str] | None) -> None:
            if not res:
                return
            target_field, tr = res
            logger.info(
                "[整句翻译] 已为卡片 #%d 回写翻译: %s=%s",
                note_id,
                target_field,
                tr,
            )
            preview = tr[:24] + ("…" if len(tr) > 24 else "")
            self.show_toast(f"✓ 已为整句卡自动补充翻译: {preview}")

        def _err(exc: Exception) -> None:
            logger.warning("[整句翻译] 卡片 #%d 翻译或回写失败: %s", note_id, exc)

        self.services.run_async(_work, _ok, _err)

    def _prompt_force_duplicate(
        self,
        draft: LapisNoteDraft,
        *,
        count: int = 0,
        reason: str = "",
    ) -> None:
        dialog = Adw.AlertDialog()
        dialog.set_heading("是否强制重复添加？")
        if count > 0:
            body = f"牌组「{draft.deck_name}」中已存在 {count} 张词条为「{draft.expression}」的卡片。"
        elif reason:
            body = f"Anki 提示该词条已存在（{reason}）。是否仍然强制添加？"
        else:
            body = f"牌组「{draft.deck_name}」中已存在相同词条「{draft.expression}」。是否强制重复添加？"
        dialog.set_body(body)
        dialog.add_response("cancel", "取消")
        dialog.add_response("force", "强制重复添加")
        dialog.set_response_appearance("force", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            self._last_dup_dialog = None
            if response == "force":
                self._submit_draft_to_anki(draft, allow_duplicate=True)

        dialog.connect("response", _on_response)
        self._last_dup_dialog = dialog
        dialog.present(self)

    def open_logs(self) -> Any:
        from hiroba.ui.log_window import LogWindow

        existing = getattr(self, "_log_window", None)
        if existing is not None and existing.get_visible():
            existing.present()
            return existing
        win = LogWindow(transient_for=self)
        self._log_window = win
        win.present()
        return win

    def open_settings(self) -> Any:
        from hiroba.ui.settings_window import SettingsWindow

        win = SettingsWindow(
            services=self.services,
            transient_for=self,
            on_saved=self._on_settings_saved,
        )
        self._settings_window = win
        win.present()
        return win

    def _on_settings_saved(self, new_config: Any) -> None:
        self.config = new_config
        target_deck = (
            (self.config.english_deck or "english")
            if self._language_mode == "en"
            else (self.config.default_deck or "japanese")
        )
        self.set_selected_deck(target_deck)
        self.tags_entry.set_text(" ".join(self.config.default_tags or ["hiroba"]))
        self.picture_attach_check.set_active(bool(self.config.ocr_attach_screenshot))
        self._last_audio_key = None
        if not self._audio_source_overridden:
            self._current_audio_source = self._default_concrete_audio_source()
        self._sync_audio_source_button()
        self.reload_shortcuts()
        if self.services.on_config_changed is not None:
            self.services.on_config_changed(self.config)
        self.refresh_anki_status()
        self.show_toast("设置已保存")

    @staticmethod
    def _clear_box(box: Gtk.Box) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
