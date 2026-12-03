"""Anki and LLM preference pages for Hiroba SettingsWindow."""

from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from hiroba.config import AppConfig
from hiroba.models import CardType
from hiroba.ui.main.helpers import CARD_TYPE_ITEMS

logger = logging.getLogger(__name__)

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



class SettingsAnkiLlmMixin:
    """AnkiConnect, Lapis/English model, LLM presets, and batch backfill tabs."""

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

    def _apply_anki_llm_to_config(self, cfg: AppConfig) -> None:
        """Persist Anki, Lapis/English model, and LLM tab widget values into ``cfg``."""
        cfg.ankiconnect_url = self.anki_url_row.get_text().strip() or "http://127.0.0.1:8765"
        cfg.ankiconnect_api_key = self.anki_key_row.get_text().strip()
        cfg.default_deck = self.default_deck_row.get_text().strip() or "japanese"
        cfg.default_model = self.default_model_row.get_text().strip() or "Lapis"
        cfg.auto_detect_language = bool(self.auto_detect_lang_row.get_active())
        cfg.english_deck = self.english_deck_row.get_text().strip() or "english"
        cfg.english_model = self.english_model_row.get_text().strip() or "Hiroba English"

        ct_idx = self.default_card_type_row.get_selected()
        if 0 <= ct_idx < len(CARD_TYPE_ITEMS):
            cfg.default_card_type = CARD_TYPE_ITEMS[ct_idx][0].value
        else:
            cfg.default_card_type = CardType.VOCAB.value

        cfg.default_tags = [t for t in self.default_tags_row.get_text().split() if t]

        cfg.llm_base_url = (
            self.llm_base_url_row.get_text().strip() or "https://api.openai.com/v1"
        )
        cfg.llm_api_key = self.llm_api_key_row.get_text().strip()
        cfg.llm_model = self.llm_model_row.get_text().strip() or "gpt-4o-mini"
        cfg.llm_vision_model = self.llm_vision_model_row.get_text().strip()
        lang_idx = self.llm_lang_row.get_selected()
        if 0 <= lang_idx < len(self._target_langs):
            cfg.llm_target_lang = self._target_langs[lang_idx]
        cfg.llm_auto_pitch_after_add = bool(self.llm_auto_pitch_row.get_active())
        cfg.llm_auto_translate_sentence_after_add = bool(
            self.llm_auto_translate_sentence_row.get_active()
        )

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

        self._tasks.submit(_work, _ok, _err)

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

        self._tasks.submit(_work, _ok, _err)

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

        self._tasks.submit(_work, _ok, _err)

    def _run_backfill_pitch(self) -> None:
        from hiroba.audio import AudioService
        from hiroba.llm import LLMClient
        from hiroba.ui.async_runner import TaskHandle
        from hiroba.ui.services import backfill_hiroba_pitch_and_audio

        anki = self.services.anki
        if anki is None:
            self._show_toast("AnkiConnect 客户端未初始化")
            return

        cfg_snapshot = deepcopy(self.apply_to_config())
        llm = self.services.llm if self.services.llm is not None else LLMClient(cfg_snapshot)
        audio_service = (
            self.services.audio if self.services.audio is not None else AudioService(cfg_snapshot)
        )
        ja_model = cfg_snapshot.default_model or "Lapis"
        en_model = getattr(cfg_snapshot, "english_model", "") or "Hiroba English"

        self.backfill_pitch_btn.set_sensitive(False)
        self.backfill_pitch_row.set_subtitle("正在扫描 Anki 中缺少声调或音频的 Hiroba 卡片...")

        def _work(handle: TaskHandle) -> dict[str, Any]:
            cancel_ev = handle.cancel_event

            def _on_progress(done: int, total: int, expr: str) -> None:
                if self._destroyed or cancel_ev.is_set():
                    return
                GLib.idle_add(
                    lambda d=done, t=total, e=expr: (
                        (not self._destroyed)
                        and self.backfill_pitch_row.set_subtitle(
                            f"正在补充声调/音频 ({d}/{t})：{e}"
                        ),
                        False,
                    )[1]
                )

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
                cancel_event=cancel_ev,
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

        self._tasks.submit(
            _work,
            _ok,
            _err,
            key="backfill",
            on_discard=lambda: self.backfill_pitch_btn.set_sensitive(True),
            pass_handle=True,
        )
