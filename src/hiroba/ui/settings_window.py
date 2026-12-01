"""Libadwaita PreferencesWindow for configuring Hiroba."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from hiroba.config import AppConfig
from hiroba.hotkeys import (
    GLOBAL_SHORTCUT_SPECS,
    GnomeGlobalShortcutManager,
    format_accel_human,
)
from hiroba.models import CardType, DictionaryInfo
from hiroba.ui.main_window import CARD_TYPE_ITEMS, load_css
from hiroba.ui.services import UIServices

LLM_PRESETS: list[tuple[str, str, str, str]] = [
    ("Custom (自定义)", "", "", ""),
    ("OpenAI", "https://api.openai.com/v1", "gpt-4o-mini", "gpt-4o-mini"),
    ("DeepSeek", "https://api.deepseek.com/v1", "deepseek-chat", ""),
    (
        "Gemini (OpenAI 兼容)",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-2.5-flash",
        "gemini-2.5-flash",
    ),
    ("Ollama (本地)", "http://127.0.0.1:11434/v1", "qwen2.5:7b", ""),
]

TARGET_LANGUAGES: list[str] = ["简体中文", "English", "繁體中文", "日本語"]

OCR_BACKENDS: list[tuple[str, str]] = [
    ("auto", "自动选择 (Auto)"),
    ("vision_llm", "Vision LLM (多模态)"),
    ("manga_ocr", "Manga OCR (本地日语)"),
    ("rapidocr", "RapidOCR (本地轻量)"),
    ("tesseract", "Tesseract OCR (命令行)"),
]

AUDIO_SOURCES: list[tuple[str, str, str]] = [
    ("auto", "自动回退", "依次尝试 JapanesePod101 → VOICEVOX → Google TTS"),
    ("jpod101", "JapanesePod101", "JapanesePod101 真人日语词典发音"),
    ("voicevox", "VOICEVOX 本地", "本地 VOICEVOX 语音合成引擎"),
    ("google_tts", "Google TTS", "Google Translate 日语在线 TTS"),
    ("none", "禁用自动获取", "不自动联网获取，仅保留手动录音"),
]


def _configure_full_text_combo_row(
    row: Adw.ComboRow,
    descriptions: list[str] | None = None,
) -> None:
    """Attach non-ellipsizing factories so Adw.ComboRow labels never clip with '...'."""
    # Selected value shown on the right side of the row
    value_factory = Gtk.SignalListItemFactory()

    def _on_setup_value(_f: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        lbl = Gtk.Label()
        lbl.set_xalign(1.0)
        lbl.set_ellipsize(Pango.EllipsizeMode.NONE)
        lbl.set_single_line_mode(True)
        item.set_child(lbl)

    def _on_bind_value(_f: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        lbl = item.get_child()
        obj = item.get_item()
        if isinstance(lbl, Gtk.Label) and obj is not None:
            lbl.set_text(obj.get_string())

    value_factory.connect("setup", _on_setup_value)
    value_factory.connect("bind", _on_bind_value)
    row.set_factory(value_factory)

    # Full-width items inside the dropdown popover (no ellipsis truncation!)
    list_factory = Gtk.SignalListItemFactory()

    def _on_setup_list(_f: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        outer.set_margin_top(4)
        outer.set_margin_bottom(4)
        outer.set_margin_start(4)
        outer.set_margin_end(4)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_box.set_hexpand(True)

        title_lbl = Gtk.Label()
        title_lbl.set_xalign(0.0)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.NONE)
        title_lbl.set_single_line_mode(True)
        text_box.append(title_lbl)

        desc_lbl = Gtk.Label()
        desc_lbl.set_xalign(0.0)
        desc_lbl.set_ellipsize(Pango.EllipsizeMode.NONE)
        desc_lbl.set_wrap(False)
        desc_lbl.add_css_class("dim-label")
        desc_lbl.add_css_class("caption")
        desc_lbl.set_visible(False)
        text_box.append(desc_lbl)

        check = Gtk.Image.new_from_icon_name("object-select-symbolic")
        check.set_valign(Gtk.Align.CENTER)
        check.set_visible(False)

        outer.append(text_box)
        outer.append(check)
        outer._title_lbl = title_lbl  # type: ignore[attr-defined]
        outer._desc_lbl = desc_lbl  # type: ignore[attr-defined]
        outer._check_img = check  # type: ignore[attr-defined]
        item.set_child(outer)

    def _on_bind_list(_f: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        outer = item.get_child()
        obj = item.get_item()
        if outer is None or obj is None:
            return
        pos = item.get_position()
        title_lbl: Gtk.Label = outer._title_lbl  # type: ignore[attr-defined]
        desc_lbl: Gtk.Label = outer._desc_lbl  # type: ignore[attr-defined]
        check: Gtk.Image = outer._check_img  # type: ignore[attr-defined]

        title_lbl.set_text(obj.get_string())
        if descriptions is not None and 0 <= pos < len(descriptions) and descriptions[pos]:
            desc_lbl.set_text(descriptions[pos])
            desc_lbl.set_visible(True)
        else:
            desc_lbl.set_visible(False)
        check.set_visible(pos == row.get_selected())

    list_factory.connect("setup", _on_setup_list)
    list_factory.connect("bind", _on_bind_list)
    row.set_list_factory(list_factory)


class SettingsWindow(Adw.PreferencesWindow):
    """4-tab Libadwaita preferences window for Anki, LLM, Yomitan, and OCR/Audio/Bridge."""

    def __init__(
        self,
        services: UIServices | None = None,
        transient_for: Gtk.Window | None = None,
        on_saved: Callable[[AppConfig], None] | None = None,
    ) -> None:
        super().__init__(transient_for=transient_for, modal=transient_for is not None)
        load_css()

        self.services = services or UIServices()
        self.config = self.services.config
        self._on_saved = on_saved
        self._dict_rows: list[Gtk.Widget] = []
        self._folder_rows: list[Gtk.Widget] = []
        self._ocr_status_rows: list[Gtk.Widget] = []
        self._audio_source_rows: list[Gtk.Widget] = []
        self._shortcut_values: dict[str, str] = {}
        self._shortcut_buttons: dict[str, Gtk.ToggleButton] = {}
        self._applying_preset = False

        self.set_title("Hiroba 设置")
        self.set_default_size(580, 600)
        self.set_search_enabled(True)

        self._build_anki_page()
        self._build_llm_page()
        self._build_yomitan_page()
        self._build_ocr_audio_page()
        self._build_shortcuts_page()

        self.connect("close-request", self._on_close_request)

    # ------------------------------------------------------------------
    # Tab 1: Anki
    # ------------------------------------------------------------------

    def _build_anki_page(self) -> None:
        page = Adw.PreferencesPage(
            title="Anki",
            icon_name="network-server-symbolic",
        )

        conn_group = Adw.PreferencesGroup(
            title="AnkiConnect 连接",
            description="连接本地 Anki 桌面端（需安装 AnkiConnect 插件 2055492159）",
        )

        self.anki_url_row = Adw.EntryRow(title="AnkiConnect URL")
        self.anki_url_row.set_text(self.config.ankiconnect_url)
        conn_group.add(self.anki_url_row)

        self.anki_key_row = Adw.PasswordEntryRow(title="API Key（可选）")
        self.anki_key_row.set_text(self.config.ankiconnect_api_key)
        conn_group.add(self.anki_key_row)

        self.anki_test_row = Adw.ActionRow(
            title="测试 AnkiConnect 连接",
            subtitle="检查 Anki 是否正在运行及可用牌组",
        )
        self.anki_test_btn = Gtk.Button(label="测试连接")
        self.anki_test_btn.set_valign(Gtk.Align.CENTER)
        self.anki_test_btn.connect("clicked", lambda *_: self._test_anki_connection())
        self.anki_test_row.add_suffix(self.anki_test_btn)
        conn_group.add(self.anki_test_row)

        page.add(conn_group)

        note_group = Adw.PreferencesGroup(
            title="Lapis 卡片默认设置",
            description="匹配 Lapis 模板字段与默认牌组",
        )

        self.default_deck_row = Adw.EntryRow(title="默认牌组 (Deck)")
        self.default_deck_row.set_text(self.config.default_deck)
        note_group.add(self.default_deck_row)

        self.default_model_row = Adw.EntryRow(title="默认笔记类型 (Model)")
        self.default_model_row.set_text(self.config.default_model)
        note_group.add(self.default_model_row)

        self.default_card_type_row = Adw.ComboRow(title="默认卡片类型")
        ct_labels = [f"{lbl} ({ct.value})" for ct, lbl, _ in CARD_TYPE_ITEMS]
        self.default_card_type_row.set_model(Gtk.StringList.new(ct_labels))
        ct_values = [ct.value for ct, _, _ in CARD_TYPE_ITEMS]
        try:
            ct_idx = ct_values.index(self.config.default_card_type)
        except ValueError:
            ct_idx = 0
        self.default_card_type_row.set_selected(ct_idx)
        note_group.add(self.default_card_type_row)

        self.default_tags_row = Adw.EntryRow(title="默认标签（空格分隔）")
        self.default_tags_row.set_text(" ".join(self.config.default_tags or ["hiroba"]))
        note_group.add(self.default_tags_row)

        page.add(note_group)

        en_group = Adw.PreferencesGroup(
            title="英文制卡与自动语言切换",
            description="根据抓取或输入的文本自动识别日语 / 英文并切换牌组与模板",
        )

        self.auto_detect_lang_row = Adw.SwitchRow(
            title="自动识别日语 / 英文模式",
            subtitle="无需手动切换，抓取英文时自动进入英文制卡模式并切到英文牌组",
        )
        self.auto_detect_lang_row.set_active(bool(self.config.auto_detect_language))
        en_group.add(self.auto_detect_lang_row)

        self.english_deck_row = Adw.EntryRow(title="英文目标牌组 (English Deck)")
        self.english_deck_row.set_text(self.config.english_deck or "english")
        en_group.add(self.english_deck_row)

        self.english_model_row = Adw.EntryRow(title="英文笔记类型 (English Model)")
        self.english_model_row.set_text(self.config.english_model or "Hiroba English")
        en_group.add(self.english_model_row)

        self.install_en_model_row = Adw.ActionRow(
            title="在 Anki 中创建英文模板",
            subtitle="一键安装 Hiroba English 模板（16 字段，支持音标/词性/例句翻译及 5 种卡型）",
        )
        self.install_en_model_btn = Gtk.Button(label="一键创建")
        self.install_en_model_btn.set_valign(Gtk.Align.CENTER)
        self.install_en_model_btn.connect("clicked", lambda *_: self._create_english_model())
        self.install_en_model_row.add_suffix(self.install_en_model_btn)
        en_group.add(self.install_en_model_row)

        page.add(en_group)
        self.add(page)

    # ------------------------------------------------------------------
    # Tab 2: LLM
    # ------------------------------------------------------------------

    def _build_llm_page(self) -> None:
        page = Adw.PreferencesPage(
            title="LLM",
            icon_name="starred-symbolic",
        )

        api_group = Adw.PreferencesGroup(
            title="OpenAI 兼容大模型接口",
            description="用于日语复合词/例句解析、释义生成以及 Vision OCR",
        )

        self.llm_preset_row = Adw.ComboRow(title="快速预设")
        self.llm_preset_row.set_model(Gtk.StringList.new([p[0] for p in LLM_PRESETS]))
        self.llm_preset_row.set_selected(self._detect_llm_preset_index())
        self.llm_preset_row.connect("notify::selected", self._on_llm_preset_changed)
        api_group.add(self.llm_preset_row)

        self.llm_base_url_row = Adw.EntryRow(title="Base URL")
        self.llm_base_url_row.set_text(self.config.llm_base_url)
        api_group.add(self.llm_base_url_row)

        self.llm_api_key_row = Adw.PasswordEntryRow(title="API Key")
        self.llm_api_key_row.set_text(self.config.llm_api_key)
        api_group.add(self.llm_api_key_row)

        self.llm_model_row = Adw.EntryRow(title="文本模型 (Model)")
        self.llm_model_row.set_text(self.config.llm_model)
        api_group.add(self.llm_model_row)

        self.llm_vision_model_row = Adw.EntryRow(title="视觉模型 (Vision Model，留空则复用文本模型)")
        self.llm_vision_model_row.set_text(self.config.llm_vision_model)
        api_group.add(self.llm_vision_model_row)

        self.llm_lang_row = Adw.ComboRow(title="目标释义语言")
        langs = list(TARGET_LANGUAGES)
        if self.config.llm_target_lang and self.config.llm_target_lang not in langs:
            langs.append(self.config.llm_target_lang)
        self._target_langs = langs
        self.llm_lang_row.set_model(Gtk.StringList.new(langs))
        self.llm_lang_row.set_selected(
            langs.index(self.config.llm_target_lang)
            if self.config.llm_target_lang in langs
            else 0
        )
        api_group.add(self.llm_lang_row)

        self.llm_test_row = Adw.ActionRow(
            title="测试 LLM 连接",
            subtitle="发送轻量请求验证接口与密钥",
        )
        self.llm_test_btn = Gtk.Button(label="测试连接")
        self.llm_test_btn.set_valign(Gtk.Align.CENTER)
        self.llm_test_btn.connect("clicked", lambda *_: self._test_llm_connection())
        self.llm_test_row.add_suffix(self.llm_test_btn)
        api_group.add(self.llm_test_row)

        page.add(api_group)

        auto_group = Adw.PreferencesGroup(
            title="AI 自动化增强",
            description="在后台自动补全词典缺失的元数据，不阻塞制卡流程",
        )
        self.llm_auto_pitch_row = Adw.SwitchRow(
            title="制卡后自动用 AI 补充日语声调",
            subtitle="添加日语单词（或句中选词）到 Anki 且当前无声调时，后台调用 LLM 分析音调并回写卡片",
        )
        self.llm_auto_pitch_row.set_active(bool(self.config.llm_auto_pitch_after_add))
        auto_group.add(self.llm_auto_pitch_row)

        self.llm_auto_translate_sentence_row = Adw.SwitchRow(
            title="整句未选词制卡后自动用 AI 添加翻译",
            subtitle="以整句模式发送到 Anki 且未勾选任何词、当前无翻译时，后台调用 LLM 翻译并回写卡片",
        )
        self.llm_auto_translate_sentence_row.set_active(
            bool(self.config.llm_auto_translate_sentence_after_add)
        )
        auto_group.add(self.llm_auto_translate_sentence_row)

        self.backfill_pitch_row = Adw.ActionRow(
            title="批量为 Hiroba 卡片补充声调与音频",
            subtitle="扫描 Anki 中所有带 hiroba 标签且缺少声调或音频的卡片并批量补齐（优先使用本地词典音频）",
        )
        self.backfill_pitch_btn = Gtk.Button(label="开始补充")
        self.backfill_pitch_btn.set_valign(Gtk.Align.CENTER)
        self.backfill_pitch_btn.connect("clicked", lambda *_: self._run_backfill_pitch())
        self.backfill_pitch_row.add_suffix(self.backfill_pitch_btn)
        auto_group.add(self.backfill_pitch_row)

        page.add(auto_group)
        self.add(page)

    def _detect_llm_preset_index(self) -> int:
        cur = (self.config.llm_base_url or "").rstrip("/")
        for idx, (_name, url, _m, _vm) in enumerate(LLM_PRESETS):
            if url and cur == url.rstrip("/"):
                return idx
        return 0

    def _on_llm_preset_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._applying_preset:
            return
        idx = row.get_selected()
        if idx <= 0 or idx >= len(LLM_PRESETS):
            return
        _name, base_url, model, vision_model = LLM_PRESETS[idx]
        self._applying_preset = True
        try:
            if base_url:
                self.llm_base_url_row.set_text(base_url)
            if model:
                self.llm_model_row.set_text(model)
            self.llm_vision_model_row.set_text(vision_model)
        finally:
            self._applying_preset = False

    # ------------------------------------------------------------------
    # Tab 3: Yomitan Dictionaries
    # ------------------------------------------------------------------

    def _build_yomitan_page(self) -> None:
        page = Adw.PreferencesPage(
            title="词典",
            icon_name="accessories-dictionary-symbolic",
        )

        import_group = Adw.PreferencesGroup(
            title="添加词典（Yomitan ZIP / MDict MDX）",
            description="支持导入 Yomitan v1/v3 词典，或直接挂载本地 .mdx 词典按需读取",
        )

        import_row = Adw.ActionRow(
            title="导入 Yomitan / Yomichan 词典 (.zip)",
            subtitle="导入词条库、音调库 (pitch) 与词频库 (freq) 至本地 SQLite",
        )
        self.import_dict_btn = Gtk.Button(label="导入 .zip")
        self.import_dict_btn.add_css_class("suggested-action")
        self.import_dict_btn.set_valign(Gtk.Align.CENTER)
        self.import_dict_btn.connect("clicked", lambda *_: self._choose_dictionary_zip())
        import_row.add_suffix(self.import_dict_btn)
        import_group.add(import_row)

        mdx_row = Adw.ActionRow(
            title="直接挂载 MDict 词典 (.mdx)",
            subtitle="仅记录文件路径按需直读磁盘，不把词条内容导入数据库",
        )
        self.add_mdx_btn = Gtk.Button(label="添加 .mdx")
        self.add_mdx_btn.set_valign(Gtk.Align.CENTER)
        self.add_mdx_btn.connect("clicked", lambda *_: self._choose_dictionary_mdx())
        mdx_row.add_suffix(self.add_mdx_btn)
        import_group.add(mdx_row)

        scan_row = Adw.ActionRow(
            title="从文件夹扫描 MDX 词典",
            subtitle="递归扫描所选目录及子目录中的全部 .mdx 并按路径挂载",
        )
        self.scan_mdx_folder_btn = Gtk.Button(label="扫描文件夹")
        self.scan_mdx_folder_btn.set_valign(Gtk.Align.CENTER)
        self.scan_mdx_folder_btn.connect("clicked", lambda *_: self._choose_mdx_folder())
        scan_row.add_suffix(self.scan_mdx_folder_btn)
        import_group.add(scan_row)

        # Import progress indicator row
        self.import_progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.import_progress_box.set_margin_top(6)
        self.import_progress_box.set_margin_bottom(6)
        self.import_progress_box.set_margin_start(12)
        self.import_progress_box.set_margin_end(12)
        self.import_progress_box.set_visible(False)

        self.import_progress_bar = Gtk.ProgressBar()
        self.import_progress_label = Gtk.Label(label="")
        self.import_progress_label.add_css_class("status-caption")
        self.import_progress_label.set_halign(Gtk.Align.START)
        self.import_progress_box.append(self.import_progress_bar)
        self.import_progress_box.append(self.import_progress_label)

        progress_row = Adw.PreferencesRow()
        progress_row.set_activatable(False)
        progress_row.set_child(self.import_progress_box)
        self.import_progress_row = progress_row
        self.import_progress_row.set_visible(False)
        import_group.add(progress_row)

        page.add(import_group)

        # Morphological Tokenizer (MeCab / Sudachi / fugashi) + Dictionary hybrid group
        from hiroba.yomitan.tokenizer import detect_tokenizer_status

        tok_info = detect_tokenizer_status()
        tok_group = Adw.PreferencesGroup(
            title="日语形态素分词引擎（MeCab / Sudachi）",
            description="独立于导入词典进行复合词与整句分词注音，并与下方词典联合查询释义",
        )
        tok_status_row = Adw.ActionRow(
            title=str(tok_info["name"]),
            subtitle=str(tok_info["detail"]),
        )
        tok_dot = Gtk.Box()
        tok_dot.set_valign(Gtk.Align.CENTER)
        tok_dot.add_css_class("status-dot")
        tok_dot.add_css_class("status-dot-ok" if tok_info["available"] else "status-dot-err")
        tok_status_row.add_prefix(tok_dot)
        tok_group.add(tok_status_row)

        self.use_morph_tok_row = Adw.SwitchRow(
            title="启用形态素引擎与词典联合分词",
            subtitle="优先精确查词典，未命中时用 MeCab/Sudachi 切分注音并从导入词典补全释义",
        )
        self.use_morph_tok_row.set_active(bool(self.config.use_morphological_tokenizer))
        tok_group.add(self.use_morph_tok_row)
        page.add(tok_group)

        # English Contextual POS Tagger (spaCy / NLTK -> builtin rules) group
        from hiroba.english_pos import detect_english_pos_status

        en_pos_info = detect_english_pos_status()
        en_pos_group = Adw.PreferencesGroup(
            title="英文上下文词性标注引擎（NLTK / spaCy）",
            description="完全独立于本地词典，在含原句时推断目标词词性并将匹配释义排在首位",
        )
        en_pos_status_row = Adw.ActionRow()
        en_pos_status_row.set_use_markup(False)
        en_pos_status_row.set_title(str(en_pos_info["name"]))
        en_pos_status_row.set_subtitle(str(en_pos_info["detail"]))
        en_pos_dot = Gtk.Box()
        en_pos_dot.set_valign(Gtk.Align.CENTER)
        en_pos_dot.add_css_class("status-dot")
        en_pos_dot.add_css_class("status-dot-ok" if en_pos_info["available"] else "status-dot-err")
        en_pos_status_row.add_prefix(en_pos_dot)
        en_pos_group.add(en_pos_status_row)

        self.use_en_pos_row = Adw.SwitchRow(
            title="启用英文词性标注引擎（NLTK / spaCy）",
            subtitle="开启后优先使用 spaCy / NLTK 离线标注；关闭或未安装时自动回退内置零依赖句法规则",
        )
        self.use_en_pos_row.set_active(bool(self.config.use_english_pos_tagger))
        en_pos_group.add(self.use_en_pos_row)
        page.add(en_pos_group)

        self.mdx_folders_group = Adw.PreferencesGroup(
            title="MDX 扫描目录",
            description="已记住的本地词典目录，可随时一键重新扫描新增 .mdx 文件",
        )
        page.add(self.mdx_folders_group)

        self.dict_list_group = Adw.PreferencesGroup(
            title="已加载词典",
            description="按优先级从上到下排序，支持 Yomitan 与 MDX 直读混排",
        )
        page.add(self.dict_list_group)
        self.add(page)

        self.refresh_mdx_folders()
        self.refresh_dictionaries()

    def refresh_mdx_folders(self) -> None:
        for row in self._folder_rows:
            self.mdx_folders_group.remove(row)
        self._folder_rows.clear()

        folders = [f for f in (self.config.mdx_folders or []) if f]
        self.mdx_folders_group.set_visible(bool(folders))
        for folder_str in folders:
            folder_path = Path(folder_str)
            exists = folder_path.is_dir()
            subtitle = folder_str if exists else f"⚠ 目录不存在 · {folder_str}"
            row = Adw.ActionRow(title=folder_path.name or folder_str, subtitle=subtitle)

            rescan_btn = Gtk.Button(icon_name="view-refresh-symbolic")
            rescan_btn.add_css_class("flat")
            rescan_btn.set_valign(Gtk.Align.CENTER)
            rescan_btn.set_tooltip_text("重新扫描此目录中的 .mdx")
            rescan_btn.set_sensitive(exists)
            rescan_btn.connect(
                "clicked",
                lambda *_, p=folder_path: self.scan_mdx_folder_async(p),
            )

            remove_btn = Gtk.Button(icon_name="user-trash-symbolic")
            remove_btn.add_css_class("flat")
            remove_btn.set_valign(Gtk.Align.CENTER)
            remove_btn.set_tooltip_text("从扫描目录列表移除（不影响已加载词典）")
            remove_btn.connect(
                "clicked",
                lambda *_, s=folder_str: self._remove_mdx_folder(s),
            )

            row.add_suffix(rescan_btn)
            row.add_suffix(remove_btn)
            self.mdx_folders_group.add(row)
            self._folder_rows.append(row)

    def _remove_mdx_folder(self, folder_str: str) -> None:
        self.config.mdx_folders = [f for f in self.config.mdx_folders if f != folder_str]
        self.refresh_mdx_folders()

    def refresh_dictionaries(self) -> None:
        for row in self._dict_rows:
            self.dict_list_group.remove(row)
        self._dict_rows.clear()

        db = self.services.db
        if db is None:
            empty = Adw.ActionRow(
                title="词典数据库未初始化",
                subtitle="请检查本地数据目录权限",
            )
            self.dict_list_group.add(empty)
            self._dict_rows.append(empty)
            return

        try:
            dicts: list[DictionaryInfo] = db.list_dictionaries()
        except Exception as exc:  # noqa: BLE001
            err_row = Adw.ActionRow(title="读取词典列表失败", subtitle=str(exc))
            self.dict_list_group.add(err_row)
            self._dict_rows.append(err_row)
            return

        if not dicts:
            empty = Adw.ActionRow(
                title="尚未添加词典",
                subtitle="点击上方「导入 .zip」或「添加 .mdx」挂载 JMdict / 大辞林 / 明镜等词典",
            )
            self.dict_list_group.add(empty)
            self._dict_rows.append(empty)
            return

        for idx, d in enumerate(dicts):
            is_mdx = getattr(d, "source_type", "yomitan") == "mdx"
            if is_mdx:
                mdx_path = Path(d.source_path) if d.source_path else None
                mdx_name = mdx_path.name if mdx_path else "MDX"
                missing_tag = " · ⚠ 文件缺失" if (mdx_path is not None and not mdx_path.is_file()) else ""
                subtitle = f"MDX 路径直读 · {d.revision} · 词条 {d.term_count:,} · {mdx_name}{missing_tag}"
            else:
                subtitle = f"Yomitan v{d.format_version} · {d.revision} · 词条 {d.term_count:,} / 元数据 {d.meta_count:,}"
            row = Adw.ActionRow(title=d.title, subtitle=subtitle)

            switch = Gtk.Switch()
            switch.set_active(bool(d.enabled))
            switch.set_valign(Gtk.Align.CENTER)
            switch.set_tooltip_text("启用 / 停用词典")
            switch.connect(
                "state-set",
                lambda _sw, state, dict_id=d.id: self._toggle_dict(dict_id, state),
            )

            up_btn = Gtk.Button(icon_name="go-up-symbolic")
            up_btn.add_css_class("flat")
            up_btn.set_valign(Gtk.Align.CENTER)
            up_btn.set_sensitive(idx > 0)
            up_btn.set_tooltip_text("提高优先级")
            up_btn.connect(
                "clicked",
                lambda *_, pos=idx, all_dicts=dicts: self._move_dict(all_dicts, pos, -1),
            )

            down_btn = Gtk.Button(icon_name="go-down-symbolic")
            down_btn.add_css_class("flat")
            down_btn.set_valign(Gtk.Align.CENTER)
            down_btn.set_sensitive(idx < len(dicts) - 1)
            down_btn.set_tooltip_text("降低优先级")
            down_btn.connect(
                "clicked",
                lambda *_, pos=idx, all_dicts=dicts: self._move_dict(all_dicts, pos, 1),
            )

            del_btn = Gtk.Button(icon_name="user-trash-symbolic")
            del_btn.add_css_class("flat")
            del_btn.set_valign(Gtk.Align.CENTER)
            del_btn.set_tooltip_text("删除此词典")
            del_btn.connect(
                "clicked",
                lambda *_, dict_id=d.id, title=d.title: self._delete_dict(dict_id, title),
            )

            row.add_suffix(switch)
            row.add_suffix(up_btn)
            row.add_suffix(down_btn)
            row.add_suffix(del_btn)
            self.dict_list_group.add(row)
            self._dict_rows.append(row)

    def _toggle_dict(self, dict_id: int, enabled: bool) -> bool:
        if self.services.db is not None:
            self.services.db.set_enabled(dict_id, enabled)
        return False

    def _move_dict(self, dicts: list[DictionaryInfo], idx: int, delta: int) -> None:
        db = self.services.db
        if db is None:
            return
        target = idx + delta
        if target < 0 or target >= len(dicts):
            return
        reordered = list(dicts)
        reordered[idx], reordered[target] = reordered[target], reordered[idx]
        for new_prio, item in enumerate(reordered):
            db.set_priority(item.id, new_prio)
        self.refresh_dictionaries()

    def _delete_dict(self, dict_id: int, title: str) -> None:
        db = self.services.db
        if db is None:
            return
        db.delete_dictionary(dict_id)
        self.refresh_dictionaries()
        self.add_toast(Adw.Toast.new(f"已删除词典: {title}"))

    def _choose_dictionary_zip(self) -> None:
        if self.services.db is None:
            self.add_toast(Adw.Toast.new("词典数据库未就绪"))
            return

        dialog = Gtk.FileDialog(title="选择 Yomitan ZIP 词典")
        zip_filter = Gtk.FileFilter()
        zip_filter.set_name("Yomitan ZIP 词典 (*.zip)")
        zip_filter.add_pattern("*.zip")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(zip_filter)
        dialog.set_filters(filters)

        def _on_open_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = dlg.open_finish(res)
            except GLib.Error:
                return
            if gfile is None:
                return
            path = gfile.get_path()
            if path:
                self.import_dictionary_async(Path(path))

        dialog.open(self, None, _on_open_done)

    def import_dictionary_async(self, zip_path: Path) -> None:
        db = self.services.db
        if db is None:
            return

        self.import_dict_btn.set_sensitive(False)
        self.import_progress_row.set_visible(True)
        self.import_progress_box.set_visible(True)
        self.import_progress_bar.set_fraction(0.05)
        self.import_progress_label.set_text(f"正在导入 {zip_path.name}...")

        def _progress(fraction: float, msg: str) -> None:
            GLib.idle_add(
                lambda f=fraction, m=msg: (
                    self.import_progress_bar.set_fraction(max(0.0, min(1.0, float(f)))),
                    self.import_progress_label.set_text(m),
                    False,
                )[2]
            )

        def _work() -> DictionaryInfo:
            return db.import_zip(zip_path, progress_cb=_progress)

        def _ok(info: DictionaryInfo) -> None:
            self.import_dict_btn.set_sensitive(True)
            self.import_progress_row.set_visible(False)
            self.refresh_dictionaries()
            self.add_toast(
                Adw.Toast.new(f"✓ 已导入「{info.title}」({info.term_count:,} 词条)")
            )

        def _err(exc: Exception) -> None:
            self.import_dict_btn.set_sensitive(True)
            self.import_progress_row.set_visible(False)
            self.add_toast(Adw.Toast.new(f"导入失败: {exc}"))

        self.services.run_async(_work, _ok, _err)

    def _choose_dictionary_mdx(self) -> None:
        if self.services.db is None or not hasattr(self.services.db, "add_mdx"):
            self.add_toast(Adw.Toast.new("词典数据库未就绪"))
            return

        dialog = Gtk.FileDialog(title="选择 MDict (.mdx) 词典文件")
        mdx_filter = Gtk.FileFilter()
        mdx_filter.set_name("MDict 词典 (*.mdx)")
        mdx_filter.add_pattern("*.mdx")
        mdx_filter.add_pattern("*.MDX")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(mdx_filter)
        dialog.set_filters(filters)

        def _on_open_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = dlg.open_finish(res)
            except GLib.Error:
                return
            if gfile is None:
                return
            path = gfile.get_path()
            if path:
                self.add_mdx_async(Path(path))

        dialog.open(self, None, _on_open_done)

    def add_mdx_async(self, mdx_path: Path) -> None:
        db = self.services.db
        if db is None or not hasattr(db, "add_mdx"):
            return

        self.add_mdx_btn.set_sensitive(False)
        self.import_progress_row.set_visible(True)
        self.import_progress_box.set_visible(True)
        self.import_progress_bar.set_fraction(0.1)
        self.import_progress_label.set_text(f"正在索引 MDX: {mdx_path.name}...")

        def _progress(fraction: float, msg: str) -> None:
            GLib.idle_add(
                lambda f=fraction, m=msg: (
                    self.import_progress_bar.set_fraction(max(0.0, min(1.0, float(f)))),
                    self.import_progress_label.set_text(m),
                    False,
                )[2]
            )

        def _work() -> DictionaryInfo:
            return db.add_mdx(mdx_path, progress_cb=_progress)

        def _ok(info: DictionaryInfo) -> None:
            self.add_mdx_btn.set_sensitive(True)
            self.import_progress_row.set_visible(False)
            self.refresh_dictionaries()
            self.add_toast(
                Adw.Toast.new(f"✓ 已挂载 MDX「{info.title}」({info.term_count:,} 词条)")
            )

        def _err(exc: Exception) -> None:
            self.add_mdx_btn.set_sensitive(True)
            self.import_progress_row.set_visible(False)
            self.add_toast(Adw.Toast.new(f"挂载 MDX 失败: {exc}"))

        self.services.run_async(_work, _ok, _err)

    def _choose_mdx_folder(self) -> None:
        if self.services.db is None or not hasattr(self.services.db, "scan_mdx_directory"):
            self.add_toast(Adw.Toast.new("词典数据库未就绪"))
            return

        dialog = Gtk.FileDialog(title="选择包含 MDX 词典的文件夹")

        def _on_folder_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = dlg.select_folder_finish(res)
            except GLib.Error:
                return
            if gfile is None:
                return
            path = gfile.get_path()
            if path:
                self.scan_mdx_folder_async(Path(path))

        dialog.select_folder(self, None, _on_folder_done)

    def scan_mdx_folder_async(self, folder_path: Path) -> None:
        db = self.services.db
        if db is None or not hasattr(db, "scan_mdx_directory"):
            return

        resolved_str = str(folder_path.expanduser().resolve())
        if resolved_str not in self.config.mdx_folders:
            self.config.mdx_folders.append(resolved_str)
            self.refresh_mdx_folders()

        self.scan_mdx_folder_btn.set_sensitive(False)
        self.add_mdx_btn.set_sensitive(False)
        self.import_progress_row.set_visible(True)
        self.import_progress_box.set_visible(True)
        self.import_progress_bar.set_fraction(0.05)
        self.import_progress_label.set_text(f"正在扫描目录 {folder_path.name}...")

        def _progress(fraction: float, msg: str) -> None:
            GLib.idle_add(
                lambda f=fraction, m=msg: (
                    self.import_progress_bar.set_fraction(max(0.0, min(1.0, float(f)))),
                    self.import_progress_label.set_text(m),
                    False,
                )[2]
            )

        def _work() -> tuple[list[DictionaryInfo], list[tuple[str, str]]]:
            return db.scan_mdx_directory(folder_path, recursive=True, progress_cb=_progress)

        def _ok(res: tuple[list[DictionaryInfo], list[tuple[str, str]]]) -> None:
            mounted, errors = res
            self.scan_mdx_folder_btn.set_sensitive(True)
            self.add_mdx_btn.set_sensitive(True)
            self.import_progress_row.set_visible(False)
            self.refresh_dictionaries()
            if mounted and not errors:
                self.add_toast(Adw.Toast.new(f"✓ 扫描完成：已挂载 {len(mounted)} 本 MDX 词典"))
            elif mounted and errors:
                self.add_toast(
                    Adw.Toast.new(f"已挂载 {len(mounted)} 本 MDX，{len(errors)} 个文件解析失败")
                )
            elif errors:
                self.add_toast(Adw.Toast.new(f"扫描完成，但 {len(errors)} 个 MDX 文件解析失败"))
            else:
                self.add_toast(Adw.Toast.new(f"目录 {folder_path.name} 中未找到 .mdx 文件"))

        def _err(exc: Exception) -> None:
            self.scan_mdx_folder_btn.set_sensitive(True)
            self.add_mdx_btn.set_sensitive(True)
            self.import_progress_row.set_visible(False)
            self.add_toast(Adw.Toast.new(f"扫描失败: {exc}"))

        self.services.run_async(_work, _ok, _err)

    # ------------------------------------------------------------------
    # Tab 4: OCR, Audio & Browser Extension Bridge
    # ------------------------------------------------------------------

    def _build_ocr_audio_page(self) -> None:
        page = Adw.PreferencesPage(
            title="OCR 与扩展",
            icon_name="camera-photo-symbolic",
        )

        # OCR Group
        self.ocr_group = Adw.PreferencesGroup(
            title="截图 OCR 设置",
            description="拖动重新排列顺序，按从上到下依次尝试已启用且可用的引擎",
        )

        self.ocr_attach_row = Adw.SwitchRow(
            title="默认附带截图到 Picture 字段",
            subtitle="OCR 截图后自动勾选图片附件",
        )
        self.ocr_attach_row.set_active(bool(self.config.ocr_attach_screenshot))
        self.ocr_group.add(self.ocr_attach_row)

        from hiroba.ocr.backends import DEFAULT_OCR_BACKEND_ORDER, normalize_ocr_order

        self._ocr_order: list[str] = normalize_ocr_order(self.config.ocr_backend_order)
        self._ocr_enabled: set[str] = set(
            self.config.ocr_enabled_backends
            if self.config.ocr_enabled_backends is not None
            else DEFAULT_OCR_BACKEND_ORDER
        )
        self._tesseract_lang_value: str = self.config.ocr_tesseract_lang or "jpn+jpn_vert+eng"

        self._populate_ocr_backend_statuses()
        page.add(self.ocr_group)

        # Audio Group (same drag-priority + enable/disable logic as OCR)
        self.audio_group = Adw.PreferencesGroup(
            title="单词发音音频",
            description="配置英文口音偏好与日语在线音源优先级（拖动重新排列顺序）",
        )

        self.audio_auto_play_row = Adw.SwitchRow(
            title="查词 / AI 后自动请求音频并播放",
            subtitle="在查词和 AI 查词点击后，自动按顺序请求音源，以命中的填入主界面音频来源并自动播放",
        )
        self.audio_auto_play_row.set_active(bool(self.config.audio_auto_play_on_fetch))
        self.audio_group.add(self.audio_auto_play_row)

        self._english_accent_codes: list[str] = ["us", "gb"]
        self.english_accent_row = Adw.ComboRow(
            title="英文发音口音偏好",
            subtitle="本地 MDX/MDD 词典及在线英文发音同时包含美式与英式发音时的优先选择",
        )
        self.english_accent_row.set_model(
            Gtk.StringList.new(["美式发音 (US)", "英式发音 (UK / GB)"])
        )
        cur_accent = (getattr(self.config, "english_accent", "us") or "us").strip().lower()
        self.english_accent_row.set_selected(1 if cur_accent in ("gb", "uk") else 0)
        self.audio_group.add(self.english_accent_row)

        from hiroba.audio.service import DEFAULT_AUDIO_SOURCE_ORDER, normalize_audio_order

        self._audio_order: list[str] = normalize_audio_order(self.config.audio_source_order)
        self._audio_enabled: set[str] = set(
            self.config.audio_enabled_sources
            if self.config.audio_enabled_sources is not None
            else DEFAULT_AUDIO_SOURCE_ORDER
        )
        self._audio_status_map: dict[str, dict[str, Any]] = {}
        self._voicevox_url_value: str = self.config.voicevox_url or "http://127.0.0.1:50021"
        self._voicevox_speaker_value: int = int(self.config.voicevox_speaker)

        self._populate_audio_source_rows()
        self._probe_audio_sources_async()
        page.add(self.audio_group)

        # Browser Extension Bridge Group
        bridge_group = Adw.PreferencesGroup(
            title="浏览器扩展桥接服务",
            description="供 Chrome / Edge / Firefox 悬停与划词扩展连接",
        )

        self.bridge_enable_row = Adw.SwitchRow(
            title="启用本地 HTTP 桥接服务",
            subtitle="监听 127.0.0.1，接收扩展取词与查词请求",
        )
        self.bridge_enable_row.set_active(bool(self.config.bridge_enabled))
        bridge_group.add(self.bridge_enable_row)

        self.bridge_port_row = Adw.SpinRow.new_with_range(1024, 65535, 1)
        self.bridge_port_row.set_title("监听端口")
        self.bridge_port_row.set_value(int(self.config.bridge_port))
        bridge_group.add(self.bridge_port_row)

        is_running = bool(
            self.services.bridge is not None and getattr(self.services.bridge, "is_running", False)
        )
        status_title = "运行中" if is_running else "未启动"
        status_sub = f"http://{self.config.bridge_host}:{self.config.bridge_port}/api/health"
        self.bridge_status_row = Adw.ActionRow(
            title=f"服务状态：{status_title}",
            subtitle=status_sub,
        )
        dot = Gtk.Box()
        dot.set_valign(Gtk.Align.CENTER)
        dot.add_css_class("status-dot")
        dot.add_css_class("status-dot-ok" if is_running else "status-dot-err")
        self.bridge_status_row.add_prefix(dot)
        bridge_group.add(self.bridge_status_row)

        page.add(bridge_group)

        # Background Resident & System Tray Group
        tray_group = Adw.PreferencesGroup(
            title="后台常驻与系统托盘",
            description="在 GNOME 右上角显示托盘图标，关闭窗口时保持后台监听",
        )

        self.enable_tray_row = Adw.SwitchRow(
            title="启用右上角系统托盘图标",
            subtitle="通过 StatusNotifierItem 显示托盘图标与快捷菜单",
        )
        self.enable_tray_row.set_active(bool(self.config.enable_tray))
        tray_group.add(self.enable_tray_row)

        self.minimize_to_tray_row = Adw.SwitchRow(
            title="关闭窗口时最小化到托盘常驻",
            subtitle="后台保持浏览器插件与快捷键随时可用，可从托盘菜单退出",
        )
        self.minimize_to_tray_row.set_active(bool(self.config.minimize_to_tray))
        tray_group.add(self.minimize_to_tray_row)

        page.add(tray_group)
        self.add(page)

    # ------------------------------------------------------------------
    # Tab 5: Global & In-Window Keyboard Shortcuts
    # ------------------------------------------------------------------

    _MODIFIER_KEYVALS = frozenset(
        {
            Gdk.KEY_Shift_L,
            Gdk.KEY_Shift_R,
            Gdk.KEY_Control_L,
            Gdk.KEY_Control_R,
            Gdk.KEY_Alt_L,
            Gdk.KEY_Alt_R,
            Gdk.KEY_Meta_L,
            Gdk.KEY_Meta_R,
            Gdk.KEY_Super_L,
            Gdk.KEY_Super_R,
            Gdk.KEY_Hyper_L,
            Gdk.KEY_Hyper_R,
            Gdk.KEY_ISO_Level3_Shift,
        }
    )

    _WINDOW_SHORTCUT_SPECS: tuple[tuple[str, str, str], ...] = (
        ("shortcut_clear", "清空当前卡片", "一键清空词条、读音、释义、例句与附件"),
        ("shortcut_clipboard_text", "剪贴板文本取词", "读取剪贴板文字并自动查词"),
        ("shortcut_add_note", "添加到 Anki", "提交当前 Lapis 卡片到 Anki"),
        ("shortcut_focus_expr", "聚焦词条输入框", "快速回到词条输入框继续输入"),
        ("shortcut_llm_analyze", "AI 补全读音与释义", "调用 LLM 接口解析当前词条/句子"),
        ("shortcut_ocr_screenshot", "区域截图 OCR", "框选屏幕区域并执行 OCR 识别"),
        ("shortcut_ocr_clipboard", "剪贴板图片 OCR", "对剪贴板中的图片执行 OCR 识别"),
    )

    def _make_shortcut_row(
        self,
        config_field: str,
        title: str,
        subtitle: str,
    ) -> Adw.ActionRow:
        initial = str(getattr(self.config, config_field, "") or "").strip()
        self._shortcut_values[config_field] = initial

        row = Adw.ActionRow(title=title, subtitle=subtitle)

        record_btn = Gtk.ToggleButton(label=format_accel_human(initial))
        record_btn.set_valign(Gtk.Align.CENTER)
        record_btn.set_tooltip_text("点击后按下组合键进行录制（Esc 取消，Backspace 清除）")
        self._shortcut_buttons[config_field] = record_btn

        def _refresh_btn() -> None:
            val = self._shortcut_values.get(config_field, "")
            record_btn.set_label(format_accel_human(val))

        def _on_toggled(btn: Gtk.ToggleButton) -> None:
            if btn.get_active():
                # Untoggle any other active recorder
                for other_field, other_btn in self._shortcut_buttons.items():
                    if other_field != config_field and other_btn.get_active():
                        other_btn.set_active(False)
                btn.set_label("请按键…")
                btn.grab_focus()
            else:
                _refresh_btn()

        record_btn.connect("toggled", _on_toggled)

        key_ctrl = Gtk.EventControllerKey()

        def _on_key_pressed(
            _ctrl: Gtk.EventControllerKey,
            keyval: int,
            _keycode: int,
            state: Gdk.ModifierType,
        ) -> bool:
            if not record_btn.get_active():
                return False
            if keyval in self._MODIFIER_KEYVALS:
                return True
            if keyval == Gdk.KEY_Escape:
                record_btn.set_active(False)
                return True
            mods = state & Gtk.accelerator_get_default_mod_mask()
            if keyval == Gdk.KEY_BackSpace and mods == 0:
                self._shortcut_values[config_field] = ""
                record_btn.set_active(False)
                return True
            accel = Gtk.accelerator_name(keyval, mods)
            if accel:
                self._shortcut_values[config_field] = accel
                record_btn.set_active(False)
            return True

        key_ctrl.connect("key-pressed", _on_key_pressed)
        record_btn.add_controller(key_ctrl)

        clear_btn = Gtk.Button(icon_name="edit-clear-symbolic")
        clear_btn.add_css_class("flat")
        clear_btn.set_valign(Gtk.Align.CENTER)
        clear_btn.set_tooltip_text("清除此快捷键")
        clear_btn.connect(
            "clicked",
            lambda *_: (
                self._shortcut_values.__setitem__(config_field, ""),
                record_btn.set_active(False),
                _refresh_btn(),
            ),
        )

        row.add_suffix(record_btn)
        row.add_suffix(clear_btn)
        return row

    def _build_shortcuts_page(self) -> None:
        page = Adw.PreferencesPage(
            title="快捷键",
            icon_name="preferences-desktop-keyboard-symbolic",
        )

        # Group 1: System-wide global shortcuts
        global_group = Adw.PreferencesGroup(
            title="全局快捷键（系统级 · 后台常驻生效）",
            description="点击右侧按钮直接按下组合键录制，然后点击「同步到系统」写入 GNOME 全局快捷键",
        )
        for spec in GLOBAL_SHORTCUT_SPECS:
            short_title = spec.label.replace("Hiroba: ", "")
            global_group.add(
                self._make_shortcut_row(spec.config_field, short_title, spec.description)
            )

        mgr = GnomeGlobalShortcutManager()
        supported = mgr.is_supported()
        sync_sub = (
            "自动写入 GNOME 自定义快捷键（不覆盖你的已有系统快捷键）"
            if supported
            else "未检测到 GNOME gsettings，请在系统快捷键中手动绑定 hiroba --trigger 命令"
        )
        self.global_sync_row = Adw.ActionRow(
            title="同步到 GNOME 系统全局快捷键",
            subtitle=sync_sub,
        )

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_box.set_valign(Gtk.Align.CENTER)

        self.apply_global_btn = Gtk.Button(label="同步到系统")
        self.apply_global_btn.add_css_class("suggested-action")
        self.apply_global_btn.set_sensitive(supported)
        self.apply_global_btn.connect("clicked", lambda *_: self._apply_global_shortcuts())
        btn_box.append(self.apply_global_btn)

        self.clear_global_btn = Gtk.Button(label="清除系统绑定")
        self.clear_global_btn.set_sensitive(supported)
        self.clear_global_btn.connect("clicked", lambda *_: self._remove_global_shortcuts())
        btn_box.append(self.clear_global_btn)

        self.global_sync_row.add_suffix(btn_box)
        global_group.add(self.global_sync_row)
        page.add(global_group)

        # Group 2: In-window shortcuts
        win_group = Adw.PreferencesGroup(
            title="窗口内快捷键（焦点在 Hiroba 窗口时生效）",
            description="支持自定义清空、查词、AI 补全与 OCR 快捷键，保存后立即生效",
        )
        for field_name, title, desc in self._WINDOW_SHORTCUT_SPECS:
            win_group.add(self._make_shortcut_row(field_name, title, desc))

        reset_row = Adw.ActionRow(
            title="恢复默认快捷键",
            subtitle="重置所有窗口内与全局快捷键为推荐默认值（如 Alt+R 清空）",
        )
        reset_btn = Gtk.Button(label="恢复默认")
        reset_btn.set_valign(Gtk.Align.CENTER)
        reset_btn.connect("clicked", lambda *_: self._reset_default_shortcuts())
        reset_row.add_suffix(reset_btn)
        win_group.add(reset_row)

        page.add(win_group)
        self.add(page)

    def _apply_global_shortcuts(self) -> None:
        self.apply_to_config()
        mgr = GnomeGlobalShortcutManager()
        ok, msg = mgr.apply_shortcuts(self.config)
        self.global_sync_row.set_subtitle(f"{'✓' if ok else '✗'} {msg}")
        self.add_toast(Adw.Toast.new(msg))

    def _remove_global_shortcuts(self) -> None:
        mgr = GnomeGlobalShortcutManager()
        ok, msg = mgr.remove_all_shortcuts()
        self.global_sync_row.set_subtitle(f"{'✓' if ok else '✗'} {msg}")
        self.add_toast(Adw.Toast.new(msg))

    def _reset_default_shortcuts(self) -> None:
        defaults = AppConfig()
        for field_name, btn in self._shortcut_buttons.items():
            val = str(getattr(defaults, field_name, "") or "")
            self._shortcut_values[field_name] = val
            btn.set_active(False)
            btn.set_label(format_accel_human(val))
        self.add_toast(Adw.Toast.new("已恢复默认快捷键"))

    @staticmethod
    def _reorder_id_list(items: list[str], src_id: str, dst_id: str) -> list[str]:
        if src_id == dst_id or src_id not in items or dst_id not in items:
            return list(items)
        new_list = [x for x in items if x != src_id]
        dst_idx = new_list.index(dst_id)
        if items.index(src_id) < items.index(dst_id):
            new_list.insert(dst_idx + 1, src_id)
        else:
            new_list.insert(dst_idx, src_id)
        return new_list

    def _attach_drag_reorder(
        self,
        row: Adw.ActionRow,
        item_id: str,
        group_tag: str,
        on_reorder: Callable[[str, str], None],
    ) -> Gtk.Image:
        """Add a 2x3 drag-handle prefix icon and GTK4 drag-and-drop reordering to a row."""
        handle = Gtk.Image.new_from_icon_name("list-drag-handle-symbolic")
        handle.add_css_class("drag-handle")
        handle.set_valign(Gtk.Align.CENTER)
        handle.set_tooltip_text("上下拖动调整优先级")
        handle.set_cursor(Gdk.Cursor.new_from_name("grab"))

        drag_src = Gtk.DragSource()
        drag_src.set_actions(Gdk.DragAction.MOVE)
        token = f"{group_tag}:{item_id}"

        def _on_prepare(_src: Gtk.DragSource, _x: float, _y: float) -> Gdk.ContentProvider:
            return Gdk.ContentProvider.new_for_value(token)

        def _on_drag_begin(src: Gtk.DragSource, _drag: Gdk.Drag) -> None:
            paintable = Gtk.WidgetPaintable.new(row)
            src.set_icon(paintable, 16, 16)

        drag_src.connect("prepare", _on_prepare)
        drag_src.connect("drag-begin", _on_drag_begin)
        row.add_controller(drag_src)

        drop_target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)

        def _on_enter(_target: Gtk.DropTarget, _x: float, _y: float) -> Gdk.DragAction:
            row.add_css_class("drag-drop-target")
            return Gdk.DragAction.MOVE

        def _on_leave(_target: Gtk.DropTarget) -> None:
            row.remove_css_class("drag-drop-target")

        def _on_drop(_target: Gtk.DropTarget, value: Any, _x: float, _y: float) -> bool:
            row.remove_css_class("drag-drop-target")
            if not isinstance(value, str) or not value.startswith(f"{group_tag}:"):
                return False
            src_id = value.split(":", 1)[1]
            if src_id and src_id != item_id:
                on_reorder(src_id, item_id)
                return True
            return False

        drop_target.connect("enter", _on_enter)
        drop_target.connect("leave", _on_leave)
        drop_target.connect("drop", _on_drop)
        row.add_controller(drop_target)
        return handle

    def _make_tesseract_config_button(self, parent_row: Adw.ActionRow, base_detail: str) -> Gtk.MenuButton:
        """Create a compact gear popover button for Tesseract language settings."""
        btn = Gtk.MenuButton(icon_name="emblem-system-symbolic")
        btn.add_css_class("flat")
        btn.add_css_class("circular")
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_tooltip_text("配置 Tesseract 语言包")

        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_size_request(260, -1)

        title = Gtk.Label(label="Tesseract 语言包")
        title.set_xalign(0.0)
        title.add_css_class("heading")
        box.append(title)

        entry = Gtk.Entry()
        entry.set_text(self._tesseract_lang_value)
        entry.set_placeholder_text("jpn+jpn_vert+eng")

        def _on_changed(e: Gtk.Entry) -> None:
            self._tesseract_lang_value = e.get_text().strip() or "jpn+jpn_vert+eng"
            parent_row.set_subtitle(f"语言包: {self._tesseract_lang_value} · {base_detail}")

        entry.connect("changed", _on_changed)
        box.append(entry)

        hint = Gtk.Label(label="自动兼容 jpn 与 script/Japanese 模型，按图片横竖排切换")
        hint.set_xalign(0.0)
        hint.set_wrap(True)
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        box.append(hint)

        pop.set_child(box)
        btn.set_popover(pop)
        return btn

    def _make_voicevox_config_button(self, parent_row: Adw.ActionRow) -> Gtk.MenuButton:
        """Create a compact gear popover button for VOICEVOX URL & speaker settings."""
        btn = Gtk.MenuButton(icon_name="emblem-system-symbolic")
        btn.add_css_class("flat")
        btn.add_css_class("circular")
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_tooltip_text("配置 VOICEVOX 地址与说话人 ID")

        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_size_request(280, -1)

        url_lbl = Gtk.Label(label="VOICEVOX 服务地址")
        url_lbl.set_xalign(0.0)
        url_lbl.add_css_class("heading")
        box.append(url_lbl)

        url_entry = Gtk.Entry()
        url_entry.set_text(self._voicevox_url_value)
        url_entry.set_placeholder_text("http://127.0.0.1:50021")
        box.append(url_entry)

        spk_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        spk_lbl = Gtk.Label(label="说话人 ID")
        spk_lbl.set_xalign(0.0)
        spk_lbl.set_hexpand(True)
        spk_spin = Gtk.SpinButton.new_with_range(0, 200, 1)
        spk_spin.set_value(self._voicevox_speaker_value)
        spk_row.append(spk_lbl)
        spk_row.append(spk_spin)
        box.append(spk_row)

        def _sync_vvx(*_args: Any) -> None:
            self._voicevox_url_value = url_entry.get_text().strip() or "http://127.0.0.1:50021"
            self._voicevox_speaker_value = int(spk_spin.get_value())
            parent_row.set_subtitle(
                f"本地语音合成 · {self._voicevox_url_value} (说话人 #{self._voicevox_speaker_value})"
            )

        url_entry.connect("changed", _sync_vvx)
        spk_spin.connect("value-changed", _sync_vvx)

        recheck_btn = Gtk.Button(label="检测 VOICEVOX 状态")
        recheck_btn.connect("clicked", lambda *_: self._probe_audio_sources_async())
        box.append(recheck_btn)

        pop.set_child(box)
        btn.set_popover(pop)
        return btn

    def _populate_ocr_backend_statuses(self) -> None:
        for row in self._ocr_status_rows:
            self.ocr_group.remove(row)
        self._ocr_status_rows.clear()

        detected = {
            str(info.get("id", "")): info
            for info in self.services.ocr_detect_fn(self.config)
            if info.get("id")
        }
        ordered_ids = list(self._ocr_order)
        for bid in detected:
            if bid not in ordered_ids:
                ordered_ids.append(bid)
        self._ocr_order = ordered_ids

        visible_ids = [bid for bid in ordered_ids if bid in detected]
        for bid in visible_ids:
            info = detected[bid]
            avail = bool(info.get("available"))
            title = str(info.get("name") or bid)
            base_detail = str(info.get("detail") or ("可用" if avail else "不可用"))
            subtitle = (
                f"语言包: {self._tesseract_lang_value} · {base_detail}"
                if bid == "tesseract"
                else base_detail
            )

            row = Adw.ActionRow(title=title, subtitle=subtitle)

            prefix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            prefix_box.set_valign(Gtk.Align.CENTER)
            handle = self._attach_drag_reorder(row, bid, "ocr", self._reorder_ocr_backend)
            dot = Gtk.Box()
            dot.set_valign(Gtk.Align.CENTER)
            dot.add_css_class("status-dot")
            dot.add_css_class("status-dot-ok" if avail else "status-dot-err")
            prefix_box.append(handle)
            prefix_box.append(dot)
            row.add_prefix(prefix_box)

            suffix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            suffix_box.set_valign(Gtk.Align.CENTER)
            if bid == "tesseract":
                suffix_box.append(self._make_tesseract_config_button(row, base_detail))

            switch = Gtk.Switch()
            switch.set_active(bid in self._ocr_enabled)
            switch.set_valign(Gtk.Align.CENTER)
            switch.set_tooltip_text("启用 / 关闭此 OCR 引擎")
            switch.connect(
                "state-set",
                lambda _sw, state, b=bid: self._toggle_ocr_backend(b, state),
            )
            suffix_box.append(switch)
            row.add_suffix(suffix_box)

            self.ocr_group.add(row)
            self._ocr_status_rows.append(row)

    def _toggle_ocr_backend(self, backend_id: str, enabled: bool) -> bool:
        if enabled:
            self._ocr_enabled.add(backend_id)
        else:
            self._ocr_enabled.discard(backend_id)
        return False

    def _reorder_ocr_backend(self, src_id: str, dst_id: str) -> None:
        self._ocr_order = self._reorder_id_list(self._ocr_order, src_id, dst_id)
        self._populate_ocr_backend_statuses()

    def _probe_audio_sources_async(self) -> None:
        """Probe audio source reachability in background and refresh red/green status dots."""
        probe_cfg = deepcopy(self.config)
        probe_cfg.voicevox_url = self._voicevox_url_value
        probe_cfg.voicevox_speaker = self._voicevox_speaker_value

        def _work() -> dict[str, dict[str, Any]]:
            return self.services.audio_detect_fn(probe_cfg)

        def _ok(status_map: dict[str, dict[str, Any]]) -> None:
            self._audio_status_map = status_map or {}
            self._populate_audio_source_rows()

        self.services.run_async(_work, _ok, lambda _e: None)

    def _populate_audio_source_rows(self) -> None:
        for row in self._audio_source_rows:
            self.audio_group.remove(row)
        self._audio_source_rows.clear()

        default_meta: dict[str, tuple[str, str]] = {
            "jpod101": ("JapanesePod101", "正在检测接口 · JapanesePod101 真人日语词典发音"),
            "voicevox": (
                "VOICEVOX 本地",
                f"正在检测接口 · {self._voicevox_url_value} (说话人 #{self._voicevox_speaker_value})",
            ),
            "google_tts": ("Google Translate TTS", "正在检测接口 · Google Translate 日语在线 TTS"),
        }

        for sid in self._audio_order:
            if sid not in default_meta:
                continue
            title, default_sub = default_meta[sid]
            status_info = self._audio_status_map.get(sid)
            if status_info is not None:
                avail = bool(status_info.get("available"))
                subtitle = str(status_info.get("detail") or default_sub)
            else:
                avail = None
                subtitle = default_sub

            row = Adw.ActionRow(title=title, subtitle=subtitle)

            prefix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            prefix_box.set_valign(Gtk.Align.CENTER)
            handle = self._attach_drag_reorder(row, sid, "audio", self._reorder_audio_source)
            dot = Gtk.Box()
            dot.set_valign(Gtk.Align.CENTER)
            dot.add_css_class("status-dot")
            if avail is True:
                dot.add_css_class("status-dot-ok")
            elif avail is False:
                dot.add_css_class("status-dot-err")
            else:
                dot.add_css_class("status-dot-pending")
            prefix_box.append(handle)
            prefix_box.append(dot)
            row.add_prefix(prefix_box)

            suffix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            suffix_box.set_valign(Gtk.Align.CENTER)
            if sid == "voicevox":
                suffix_box.append(self._make_voicevox_config_button(row))

            switch = Gtk.Switch()
            switch.set_active(sid in self._audio_enabled)
            switch.set_valign(Gtk.Align.CENTER)
            switch.set_tooltip_text("启用 / 关闭此音频来源")
            switch.connect(
                "state-set",
                lambda _sw, state, s=sid: self._toggle_audio_source(s, state),
            )
            suffix_box.append(switch)
            row.add_suffix(suffix_box)

            self.audio_group.add(row)
            self._audio_source_rows.append(row)

    def _toggle_audio_source(self, source_id: str, enabled: bool) -> bool:
        if enabled:
            self._audio_enabled.add(source_id)
        else:
            self._audio_enabled.discard(source_id)
        # Immediately propagate audio source switch changes to config / MainWindow
        self.apply_to_config()
        if self._on_saved is not None:
            self._on_saved(self.config)
        return False

    def _reorder_audio_source(self, src_id: str, dst_id: str) -> None:
        self._audio_order = self._reorder_id_list(self._audio_order, src_id, dst_id)
        self._populate_audio_source_rows()
        self.apply_to_config()
        if self._on_saved is not None:
            self._on_saved(self.config)

    # ------------------------------------------------------------------
    # Connection Tests
    # ------------------------------------------------------------------

    def _test_anki_connection(self) -> None:
        url = self.anki_url_row.get_text().strip() or "http://127.0.0.1:8765"
        api_key = self.anki_key_row.get_text().strip()
        self.anki_test_btn.set_sensitive(False)
        self.anki_test_row.set_subtitle("正在连接...")

        def _work() -> tuple[int, list[str]]:
            if self.services.anki is not None and url == self.config.ankiconnect_url:
                client = self.services.anki
            else:
                from hiroba.anki import AnkiConnectClient

                client = AnkiConnectClient(url=url, api_key=api_key)
            return client.version(), client.deck_names()

        def _ok(res: tuple[int, list[str]]) -> None:
            ver, decks = res
            self.anki_test_btn.set_sensitive(True)
            self.anki_test_row.set_subtitle(f"✓ 连接成功 · AnkiConnect v{ver} · {len(decks)} 个牌组")

        def _err(exc: Exception) -> None:
            self.anki_test_btn.set_sensitive(True)
            self.anki_test_row.set_subtitle(f"✗ 连接失败: {exc}")

        self.services.run_async(_work, _ok, _err)

    def _test_llm_connection(self) -> None:
        temp_cfg = deepcopy(self.config)
        temp_cfg.llm_base_url = self.llm_base_url_row.get_text().strip()
        temp_cfg.llm_api_key = self.llm_api_key_row.get_text().strip()
        temp_cfg.llm_model = self.llm_model_row.get_text().strip()
        temp_cfg.llm_vision_model = self.llm_vision_model_row.get_text().strip()

        self.llm_test_btn.set_sensitive(False)
        self.llm_test_row.set_subtitle("正在测试 LLM 接口...")

        def _work() -> tuple[bool, str]:
            if self.services.llm is not None and (
                temp_cfg.llm_base_url == self.config.llm_base_url
                and temp_cfg.llm_api_key == self.config.llm_api_key
                and temp_cfg.llm_model == self.config.llm_model
            ):
                return self.services.llm.test_connection()
            from hiroba.llm import LLMClient

            return LLMClient(temp_cfg).test_connection()

        def _ok(res: tuple[bool, str]) -> None:
            ok, msg = res
            self.llm_test_btn.set_sensitive(True)
            prefix = "✓" if ok else "✗"
            self.llm_test_row.set_subtitle(f"{prefix} {msg}")

        def _err(exc: Exception) -> None:
            self.llm_test_btn.set_sensitive(True)
            self.llm_test_row.set_subtitle(f"✗ 测试异常: {exc}")

        self.services.run_async(_work, _ok, _err)

    # ------------------------------------------------------------------
    # Save / Persistence
    # ------------------------------------------------------------------

    def apply_to_config(self) -> AppConfig:
        """Read all form values back into self.config."""
        self.config.ankiconnect_url = self.anki_url_row.get_text().strip() or "http://127.0.0.1:8765"
        self.config.ankiconnect_api_key = self.anki_key_row.get_text().strip()
        self.config.default_deck = self.default_deck_row.get_text().strip() or "japanese"
        self.config.default_model = self.default_model_row.get_text().strip() or "Lapis"
        self.config.auto_detect_language = bool(self.auto_detect_lang_row.get_active())
        self.config.english_deck = self.english_deck_row.get_text().strip() or "english"
        self.config.english_model = self.english_model_row.get_text().strip() or "Hiroba English"

        ct_idx = self.default_card_type_row.get_selected()
        if 0 <= ct_idx < len(CARD_TYPE_ITEMS):
            self.config.default_card_type = CARD_TYPE_ITEMS[ct_idx][0].value
        else:
            self.config.default_card_type = CardType.VOCAB.value

        tags = [t for t in self.default_tags_row.get_text().split() if t]
        self.config.default_tags = tags

        # LLM
        self.config.llm_base_url = (
            self.llm_base_url_row.get_text().strip() or "https://api.openai.com/v1"
        )
        self.config.llm_api_key = self.llm_api_key_row.get_text().strip()
        self.config.llm_model = self.llm_model_row.get_text().strip() or "gpt-4o-mini"
        self.config.llm_vision_model = self.llm_vision_model_row.get_text().strip()
        lang_idx = self.llm_lang_row.get_selected()
        if 0 <= lang_idx < len(self._target_langs):
            self.config.llm_target_lang = self._target_langs[lang_idx]
        self.config.llm_auto_pitch_after_add = bool(self.llm_auto_pitch_row.get_active())
        self.config.llm_auto_translate_sentence_after_add = bool(
            self.llm_auto_translate_sentence_row.get_active()
        )

        # OCR (drag-order + enable switches)
        self.config.ocr_backend = "auto"
        self.config.ocr_backend_order = list(self._ocr_order)
        self.config.ocr_enabled_backends = [
            bid for bid in self._ocr_order if bid in self._ocr_enabled
        ]
        self.config.ocr_tesseract_lang = (
            self._tesseract_lang_value.strip() or "jpn+jpn_vert+eng"
        )
        self.config.ocr_attach_screenshot = bool(self.ocr_attach_row.get_active())

        # Audio (drag-order + enable switches)
        self.config.audio_source = "auto"
        self.config.audio_source_order = list(self._audio_order)
        self.config.audio_enabled_sources = [
            sid for sid in self._audio_order if sid in self._audio_enabled
        ]
        self.config.audio_auto_play_on_fetch = bool(self.audio_auto_play_row.get_active())
        acc_idx = self.english_accent_row.get_selected()
        self.config.english_accent = (
            self._english_accent_codes[acc_idx]
            if 0 <= acc_idx < len(self._english_accent_codes)
            else "us"
        )
        self.config.voicevox_url = (
            self._voicevox_url_value.strip() or "http://127.0.0.1:50021"
        )
        self.config.voicevox_speaker = int(self._voicevox_speaker_value)

        # Dictionary tokenizer & English POS engine
        self.config.use_morphological_tokenizer = bool(self.use_morph_tok_row.get_active())
        self.config.use_english_pos_tagger = bool(self.use_en_pos_row.get_active())

        # Bridge
        self.config.bridge_enabled = bool(self.bridge_enable_row.get_active())
        self.config.bridge_port = int(self.bridge_port_row.get_value())

        # Tray & Background Resident
        self.config.enable_tray = bool(self.enable_tray_row.get_active())
        self.config.minimize_to_tray = bool(self.minimize_to_tray_row.get_active())

        # In-window & global shortcuts
        for field_name, accel in self._shortcut_values.items():
            if hasattr(self.config, field_name):
                setattr(self.config, field_name, accel)

        return self.config

    def _create_english_model(self) -> None:
        anki = self.services.anki
        if anki is None:
            self._show_toast("AnkiConnect 客户端未初始化")
            return
        model_name = self.english_model_row.get_text().strip() or "Hiroba English"
        deck_name = self.english_deck_row.get_text().strip() or "english"
        self.install_en_model_btn.set_sensitive(False)

        def _work() -> bool:
            anki.create_deck(deck_name)
            return bool(anki.ensure_english_model(model_name))

        def _ok(created: bool) -> None:
            self.install_en_model_btn.set_sensitive(True)
            if created:
                self._show_toast(f"✓ 已在 Anki 创建模板「{model_name}」与牌组「{deck_name}」")
            else:
                self._show_toast(f"模板「{model_name}」已存在，无需重复创建")

        def _err(exc: Exception) -> None:
            self.install_en_model_btn.set_sensitive(True)
            self._show_toast(f"创建英文模板失败: {exc}")

        self.services.run_async(_work, _ok, _err)

    def _show_toast(self, message: str, timeout: int = 4) -> None:
        """Show a Libadwaita toast notification inside SettingsWindow."""
        toast = Adw.Toast.new(str(message))
        toast.set_timeout(int(timeout))
        self.add_toast(toast)

    def _run_backfill_pitch(self) -> None:
        from hiroba.audio import AudioService
        from hiroba.llm import LLMClient
        from hiroba.ui.services import backfill_hiroba_pitch_and_audio

        anki = self.services.anki
        if anki is None:
            self._show_toast("AnkiConnect 客户端未初始化")
            return

        self.apply_to_config()
        llm = self.services.llm if self.services.llm is not None else LLMClient(self.config)
        audio_service = (
            self.services.audio if self.services.audio is not None else AudioService(self.config)
        )
        ja_model = self.config.default_model or "Lapis"
        en_model = getattr(self.config, "english_model", "") or "Hiroba English"

        self.backfill_pitch_btn.set_sensitive(False)
        self.backfill_pitch_row.set_subtitle("正在扫描 Anki 中缺少声调或音频的 Hiroba 卡片...")

        def _on_progress(done: int, total: int, expr: str) -> None:
            GLib.idle_add(
                lambda d=done, t=total, e=expr: (
                    self.backfill_pitch_row.set_subtitle(f"正在补充声调/音频 ({d}/{t})：{e}"),
                    False,
                )[1]
            )

        def _work() -> dict[str, int]:
            return backfill_hiroba_pitch_and_audio(
                anki=anki,
                llm=llm,
                audio_service=audio_service,
                db=self.services.db,
                lookup_engine=self.services.lookup_engine,
                model_names=(ja_model, en_model),
                tag="hiroba",
                backfill_pitch=True,
                backfill_audio=True,
                on_progress=_on_progress,
            )

        def _ok(stats: dict[str, Any]) -> None:
            self.backfill_pitch_btn.set_sensitive(True)
            total = int(stats.get("total", 0))
            updated = int(stats.get("updated", 0))
            pitch_cnt = int(stats.get("pitch_updated", 0))
            audio_cnt = int(stats.get("audio_updated", 0))
            skipped = int(stats.get("skipped", 0))
            failed = int(stats.get("failed", 0))
            editor_blocked = int(stats.get("editor_open_blocked", 0))
            last_error = str(stats.get("last_error") or "").strip()
            if total == 0:
                msg = "所有 Hiroba 单词卡都已有声调与音频（或暂无卡片）"
            else:
                msg = (
                    f"完成：更新 {updated} 张（声调 {pitch_cnt} / 音频 {audio_cnt}），"
                    f"跳过 {skipped} 张，失败 {failed} 张"
                )
                if editor_blocked > 0:
                    msg += "（请先关闭 Anki 浏览器/编辑窗口中打开的卡片后重试）"
                elif failed > 0 and last_error:
                    msg += f"（{last_error[:80]}）"
            self.backfill_pitch_row.set_subtitle(msg)
            self._show_toast(msg)

        def _err(exc: Exception) -> None:
            self.backfill_pitch_btn.set_sensitive(True)
            self.backfill_pitch_row.set_subtitle(f"批量补充失败: {exc}")
            self._show_toast(f"批量补充失败: {exc}")

        self.services.run_async(_work, _ok, _err)

    def save_settings(self, path: Path | None = None) -> AppConfig:
        self.apply_to_config()
        self.config.save(path)
        if self._on_saved is not None:
            self._on_saved(self.config)
        return self.config

    def _on_close_request(self, *_args: Any) -> bool:
        try:
            self.save_settings()
        except Exception:
            pass
        return False


SettingsDialog = SettingsWindow
