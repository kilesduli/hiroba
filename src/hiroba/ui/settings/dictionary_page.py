"""Dictionary (Yomitan ZIP + MDX folder) preference page for Hiroba SettingsWindow."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from hiroba.models import DictionaryInfo
from hiroba.ui.main_window import CARD_TYPE_ITEMS

logger = logging.getLogger(__name__)


class SettingsDictionaryMixin:
    """Dictionary management, MDX mounting, and tokenizer/POS status tab."""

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
            description="点击进入分别管理词典开关/语言归属与英/日语查词优先级排序",
        )

        self.dict_manage_nav_row = Adw.ActionRow(
            title="词典开关与管理",
            subtitle="正在读取词典列表...",
        )
        self.dict_manage_nav_row.set_activatable(True)
        manage_icon = Gtk.Image.new_from_icon_name("preferences-other-symbolic")
        manage_icon.set_valign(Gtk.Align.CENTER)
        self.dict_manage_nav_row.add_prefix(manage_icon)
        manage_arrow = Gtk.Image.new_from_icon_name("go-next-symbolic")
        manage_arrow.set_valign(Gtk.Align.CENTER)
        self.dict_manage_nav_row.add_suffix(manage_arrow)
        self.dict_manage_nav_row.connect("activated", lambda *_: self.open_dict_manage_subpage())
        self.dict_list_group.add(self.dict_manage_nav_row)

        self.dict_sort_nav_row = Adw.ActionRow(
            title="词典优先级排序",
            subtitle="分别调整英语与日语词典的查词顺序",
        )
        self.dict_sort_nav_row.set_activatable(True)
        sort_icon = Gtk.Image.new_from_icon_name("view-sort-ascending-symbolic")
        sort_icon.set_valign(Gtk.Align.CENTER)
        self.dict_sort_nav_row.add_prefix(sort_icon)
        sort_arrow = Gtk.Image.new_from_icon_name("go-next-symbolic")
        sort_arrow.set_valign(Gtk.Align.CENTER)
        self.dict_sort_nav_row.add_suffix(sort_arrow)
        self.dict_sort_nav_row.connect("activated", lambda *_: self.open_dict_sort_subpage())
        self.dict_list_group.add(self.dict_sort_nav_row)

        self._dict_manage_groups: dict[str, Adw.PreferencesGroup] = {}
        self._dict_manage_rows: dict[str, list[Gtk.Widget]] = {"en": [], "ja": [], "all": []}
        self._dict_manage_empty_group: Adw.PreferencesGroup | None = None
        self._dict_manage_empty_rows: list[Gtk.Widget] = []

        self._dict_sort_groups: dict[str, Adw.PreferencesGroup] = {}
        self._dict_sort_rows: dict[str, list[Gtk.Widget]] = {"en": [], "ja": [], "all": []}
        self._dict_sort_empty_group: Adw.PreferencesGroup | None = None
        self._dict_sort_empty_rows: list[Gtk.Widget] = []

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

    _DICT_LANG_OPTIONS: tuple[tuple[str, str], ...] = (
        ("en", "英语"),
        ("ja", "日语"),
        ("all", "通用"),
    )

    def _load_dicts_safe(self) -> tuple[list[DictionaryInfo], str | None]:
        db = self.services.db
        if db is None:
            return [], "词典数据库未初始化，请检查本地数据目录权限"
        try:
            return list(db.list_dictionaries()), None
        except Exception as exc:  # noqa: BLE001
            return [], f"读取词典列表失败: {exc}"

    @staticmethod
    def _group_dicts_by_lang(dicts: list[DictionaryInfo]) -> dict[str, list[DictionaryInfo]]:
        buckets: dict[str, list[DictionaryInfo]] = {"en": [], "ja": [], "all": []}
        for d in dicts:
            lang = getattr(d, "language", "all") or "all"
            if lang not in buckets:
                lang = "all"
            buckets[lang].append(d)
        return buckets

    def refresh_dictionaries(self) -> None:
        """Refresh the main dictionary overview rows and any currently open subpage."""
        dicts, err = self._load_dicts_safe()
        if err:
            self.dict_manage_nav_row.set_subtitle(err)
            self.dict_sort_nav_row.set_subtitle(err)
        elif not dicts:
            self.dict_manage_nav_row.set_subtitle("尚未添加词典 · 请先在上方导入 .zip 或挂载 .mdx")
            self.dict_sort_nav_row.set_subtitle("暂无可排序词典")
        else:
            buckets = self._group_dicts_by_lang(dicts)
            enabled_cnt = sum(1 for d in dicts if d.enabled)
            parts: list[str] = []
            if buckets["en"]:
                parts.append(f"英语 {len(buckets['en'])}")
            if buckets["ja"]:
                parts.append(f"日语 {len(buckets['ja'])}")
            if buckets["all"]:
                parts.append(f"通用 {len(buckets['all'])}")
            breakdown = f"（{' · '.join(parts)}）" if parts else ""
            self.dict_manage_nav_row.set_subtitle(
                f"已启用 {enabled_cnt} / 共 {len(dicts)} 本{breakdown}"
            )

            sort_parts: list[str] = []
            for key, label in (("en", "英语"), ("ja", "日语"), ("all", "通用")):
                names = [d.title for d in buckets[key] if d.enabled]
                if not names:
                    names = [d.title for d in buckets[key]]
                if names:
                    short = [n if len(n) <= 14 else n[:13] + "…" for n in names[:3]]
                    suffix = " …" if len(names) > 3 else ""
                    sort_parts.append(f"{label}: {' → '.join(short)}{suffix}")
            self.dict_sort_nav_row.set_subtitle(" ｜ ".join(sort_parts) if sort_parts else "分别调整英语与日语词典的查词顺序")

        if self._dict_manage_groups:
            self._populate_dict_manage_subpage(dicts, err)
        if self._dict_sort_groups:
            self._populate_dict_sort_subpage(dicts, err)

    def _build_subpage_shell(self, title: str) -> tuple[Adw.NavigationPage, Adw.PreferencesPage]:
        pref_page = Adw.PreferencesPage()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(pref_page)
        nav_page = Adw.NavigationPage.new(toolbar, title)
        return nav_page, pref_page

    def open_dict_manage_subpage(self) -> Adw.NavigationPage:
        """Open subpage for enabling/disabling, reclassifying language, and deleting dictionaries."""
        nav_page, pref_page = self._build_subpage_shell("词典开关与管理")

        empty_group = Adw.PreferencesGroup(title="已加载词典")
        en_group = Adw.PreferencesGroup(
            title="英语词典 (EN)",
            description="仅在英文查词时启用；可在此开关、切换语言或删除",
        )
        ja_group = Adw.PreferencesGroup(
            title="日语词典 (JA)",
            description="仅在日语查词时启用；可在此开关、切换语言或删除",
        )
        all_group = Adw.PreferencesGroup(
            title="通用词典 (ALL)",
            description="所有语言查词均参与查询",
        )
        pref_page.add(empty_group)
        pref_page.add(en_group)
        pref_page.add(ja_group)
        pref_page.add(all_group)

        self._dict_manage_empty_group = empty_group
        self._dict_manage_empty_rows = []
        self._dict_manage_groups = {"en": en_group, "ja": ja_group, "all": all_group}
        self._dict_manage_rows = {"en": [], "ja": [], "all": []}

        def _on_hidden(*_args: Any) -> None:
            if self._dict_manage_empty_group is empty_group:
                self._dict_manage_empty_group = None
                self._dict_manage_empty_rows = []
                self._dict_manage_groups = {}
                self._dict_manage_rows = {"en": [], "ja": [], "all": []}

        nav_page.connect("hidden", _on_hidden)

        dicts, err = self._load_dicts_safe()
        self._populate_dict_manage_subpage(dicts, err)
        self.push_subpage(nav_page)
        return nav_page

    def _populate_dict_manage_subpage(
        self,
        dicts: list[DictionaryInfo],
        err: str | None,
    ) -> None:
        empty_group = self._dict_manage_empty_group
        if empty_group is not None:
            for row in self._dict_manage_empty_rows:
                empty_group.remove(row)
            self._dict_manage_empty_rows = []
            empty_group.set_visible(False)

        for lang_key, group in self._dict_manage_groups.items():
            for row in self._dict_manage_rows.get(lang_key, []):
                group.remove(row)
            self._dict_manage_rows[lang_key] = []
            group.set_visible(False)
        self._dict_rows.clear()

        if err or not dicts:
            if empty_group is not None:
                empty_group.set_visible(True)
                msg_row = Adw.ActionRow(
                    title="尚未添加词典" if not err else "读取词典失败",
                    subtitle=err or "返回上一页导入 Yomitan .zip 或挂载本地 .mdx 词典",
                )
                empty_group.add(msg_row)
                self._dict_manage_empty_rows.append(msg_row)
                self._dict_rows.append(msg_row)
            return

        buckets = self._group_dicts_by_lang(dicts)
        lang_codes = [code for code, _lbl in self._DICT_LANG_OPTIONS]
        lang_labels = [lbl for _code, lbl in self._DICT_LANG_OPTIONS]

        for lang_key in ("en", "ja", "all"):
            group_dicts = buckets[lang_key]
            group = self._dict_manage_groups.get(lang_key)
            if group is None or not group_dicts:
                continue
            group.set_visible(True)

            for d in group_dicts:
                is_mdx = getattr(d, "source_type", "yomitan") == "mdx"
                if is_mdx:
                    mdx_path = Path(d.source_path) if d.source_path else None
                    mdx_name = mdx_path.name if mdx_path else "MDX"
                    missing_tag = " · ⚠ 文件缺失" if (mdx_path is not None and not mdx_path.is_file()) else ""
                    subtitle = f"MDX · 词条 {d.term_count:,} · {mdx_name}{missing_tag}"
                else:
                    subtitle = f"Yomitan v{d.format_version} · 词条 {d.term_count:,} / 元数据 {d.meta_count:,}"
                row = Adw.ActionRow(title=d.title, subtitle=subtitle)

                lang_dd = Gtk.DropDown.new_from_strings(lang_labels)
                lang_dd.set_valign(Gtk.Align.CENTER)
                lang_dd.set_tooltip_text("切换词典所属语言")
                cur_idx = lang_codes.index(lang_key) if lang_key in lang_codes else 2
                lang_dd.set_selected(cur_idx)
                lang_dd.connect(
                    "notify::selected",
                    lambda dd, _pspec, dict_id=d.id, prev=lang_key: self._on_dict_lang_selected(
                        dict_id, dd, prev
                    ),
                )

                switch = Gtk.Switch()
                switch.set_active(bool(d.enabled))
                switch.set_valign(Gtk.Align.CENTER)
                switch.set_tooltip_text("启用 / 停用词典")
                switch.connect(
                    "state-set",
                    lambda _sw, state, dict_id=d.id: self._toggle_dict(dict_id, state),
                )

                del_btn = Gtk.Button(icon_name="user-trash-symbolic")
                del_btn.add_css_class("flat")
                del_btn.set_valign(Gtk.Align.CENTER)
                del_btn.set_tooltip_text("删除此词典")
                del_btn.connect(
                    "clicked",
                    lambda *_, dict_id=d.id, title=d.title: self._delete_dict(dict_id, title),
                )

                row.add_suffix(lang_dd)
                row.add_suffix(switch)
                row.add_suffix(del_btn)
                group.add(row)
                self._dict_manage_rows[lang_key].append(row)
                self._dict_rows.append(row)

    def open_dict_sort_subpage(self) -> Adw.NavigationPage:
        """Open subpage dedicated to reordering English and Japanese dictionary priorities."""
        nav_page, pref_page = self._build_subpage_shell("词典优先级排序")

        empty_group = Adw.PreferencesGroup(title="词典排序")
        en_group = Adw.PreferencesGroup(
            title="英语词典排序 (EN)",
            description="越靠上优先级越高 · 拖拽左侧把手或点击上下箭头调整顺序",
        )
        ja_group = Adw.PreferencesGroup(
            title="日语词典排序 (JA)",
            description="越靠上优先级越高 · 拖拽左侧把手或点击上下箭头调整顺序",
        )
        all_group = Adw.PreferencesGroup(
            title="通用词典排序 (ALL)",
            description="越靠上优先级越高",
        )
        pref_page.add(empty_group)
        pref_page.add(en_group)
        pref_page.add(ja_group)
        pref_page.add(all_group)

        self._dict_sort_empty_group = empty_group
        self._dict_sort_empty_rows = []
        self._dict_sort_groups = {"en": en_group, "ja": ja_group, "all": all_group}
        self._dict_sort_rows = {"en": [], "ja": [], "all": []}

        def _on_hidden(*_args: Any) -> None:
            if self._dict_sort_empty_group is empty_group:
                self._dict_sort_empty_group = None
                self._dict_sort_empty_rows = []
                self._dict_sort_groups = {}
                self._dict_sort_rows = {"en": [], "ja": [], "all": []}

        nav_page.connect("hidden", _on_hidden)

        dicts, err = self._load_dicts_safe()
        self._populate_dict_sort_subpage(dicts, err)
        self.push_subpage(nav_page)
        return nav_page

    def _populate_dict_sort_subpage(
        self,
        dicts: list[DictionaryInfo],
        err: str | None,
    ) -> None:
        empty_group = self._dict_sort_empty_group
        if empty_group is not None:
            for row in self._dict_sort_empty_rows:
                empty_group.remove(row)
            self._dict_sort_empty_rows = []
            empty_group.set_visible(False)

        for lang_key, group in self._dict_sort_groups.items():
            for row in self._dict_sort_rows.get(lang_key, []):
                group.remove(row)
            self._dict_sort_rows[lang_key] = []
            group.set_visible(False)

        if err or not dicts:
            if empty_group is not None:
                empty_group.set_visible(True)
                msg_row = Adw.ActionRow(
                    title="暂无可排序词典" if not err else "读取词典失败",
                    subtitle=err or "返回上一页导入 Yomitan .zip 或挂载本地 .mdx 词典",
                )
                empty_group.add(msg_row)
                self._dict_sort_empty_rows.append(msg_row)
            return

        buckets = self._group_dicts_by_lang(dicts)
        for lang_key in ("en", "ja", "all"):
            group_dicts = buckets[lang_key]
            group = self._dict_sort_groups.get(lang_key)
            if group is None or not group_dicts:
                continue
            group.set_visible(True)

            for idx, d in enumerate(group_dicts):
                status_tag = "已启用" if d.enabled else "已停用"
                kind_tag = "MDX" if getattr(d, "source_type", "yomitan") == "mdx" else f"Yomitan v{d.format_version}"
                row = Adw.ActionRow(
                    title=d.title,
                    subtitle=f"优先级 #{idx + 1} · {status_tag} · {kind_tag}",
                )

                if hasattr(self, "_attach_drag_reorder"):
                    handle = self._attach_drag_reorder(
                        row,
                        str(d.id),
                        f"dict_{lang_key}",
                        lambda src_s, dst_s, lk=lang_key: self._reorder_dict_by_drag(lk, src_s, dst_s),
                    )
                    row.add_prefix(handle)

                up_btn = Gtk.Button(icon_name="go-up-symbolic")
                up_btn.add_css_class("flat")
                up_btn.set_valign(Gtk.Align.CENTER)
                up_btn.set_sensitive(idx > 0)
                up_btn.set_tooltip_text("提高优先级")
                up_btn.connect(
                    "clicked",
                    lambda *_, pos=idx, g_dicts=group_dicts, all_dicts=dicts: self._move_dict_in_group(
                        all_dicts, g_dicts, pos, -1
                    ),
                )

                down_btn = Gtk.Button(icon_name="go-down-symbolic")
                down_btn.add_css_class("flat")
                down_btn.set_valign(Gtk.Align.CENTER)
                down_btn.set_sensitive(idx < len(group_dicts) - 1)
                down_btn.set_tooltip_text("降低优先级")
                down_btn.connect(
                    "clicked",
                    lambda *_, pos=idx, g_dicts=group_dicts, all_dicts=dicts: self._move_dict_in_group(
                        all_dicts, g_dicts, pos, 1
                    ),
                )

                row.add_suffix(up_btn)
                row.add_suffix(down_btn)
                group.add(row)
                self._dict_sort_rows[lang_key].append(row)

    def _reorder_dict_by_drag(self, lang_key: str, src_id_str: str, dst_id_str: str) -> None:
        db = self.services.db
        if db is None:
            return
        try:
            src_id = int(src_id_str)
            dst_id = int(dst_id_str)
        except ValueError:
            return
        all_dicts = list(db.list_dictionaries())
        buckets = self._group_dicts_by_lang(all_dicts)
        group_ids = [str(d.id) for d in buckets.get(lang_key, [])]
        if src_id_str not in group_ids or dst_id_str not in group_ids or src_id == dst_id:
            return
        new_group_ids = [int(x) for x in self._reorder_id_list(group_ids, src_id_str, dst_id_str)]
        by_id = {d.id: d for d in all_dicts}
        group_iter = iter(by_id[i] for i in new_group_ids)
        group_set = set(new_group_ids)
        reordered = [next(group_iter) if d.id in group_set else d for d in all_dicts]
        for new_prio, item in enumerate(reordered):
            db.set_priority(item.id, new_prio)
        self.refresh_dictionaries()

    def _on_dict_lang_selected(self, dict_id: int, dropdown: Gtk.DropDown, prev_lang: str) -> None:
        sel = dropdown.get_selected()
        if not (0 <= sel < len(self._DICT_LANG_OPTIONS)):
            return
        new_lang = self._DICT_LANG_OPTIONS[sel][0]
        if new_lang == prev_lang:
            return
        self._set_dict_language(dict_id, new_lang)

    def _set_dict_language(self, dict_id: int, language: str) -> None:
        db = self.services.db
        if db is None or not hasattr(db, "set_language"):
            return
        db.set_language(dict_id, language)
        self.refresh_dictionaries()

    def _toggle_dict(self, dict_id: int, enabled: bool) -> bool:
        if self.services.db is not None:
            self.services.db.set_enabled(dict_id, enabled)
            # Refresh overview subtitle (without destroying the switch currently being toggled)
            dicts, err = self._load_dicts_safe()
            if not err and dicts:
                buckets = self._group_dicts_by_lang(dicts)
                enabled_cnt = sum(1 for d in dicts if d.enabled)
                parts = [
                    f"{lbl} {len(buckets[k])}"
                    for k, lbl in (("en", "英语"), ("ja", "日语"), ("all", "通用"))
                    if buckets[k]
                ]
                breakdown = f"（{' · '.join(parts)}）" if parts else ""
                self.dict_manage_nav_row.set_subtitle(
                    f"已启用 {enabled_cnt} / 共 {len(dicts)} 本{breakdown}"
                )
        return False

    def _move_dict_in_group(
        self,
        all_dicts: list[DictionaryInfo],
        group_dicts: list[DictionaryInfo],
        idx: int,
        delta: int,
    ) -> None:
        db = self.services.db
        if db is None:
            return
        target = idx + delta
        if target < 0 or target >= len(group_dicts):
            return
        src_id = group_dicts[idx].id
        dst_id = group_dicts[target].id
        reordered = list(all_dicts)
        pos_a = next((i for i, d in enumerate(reordered) if d.id == src_id), None)
        pos_b = next((i for i, d in enumerate(reordered) if d.id == dst_id), None)
        if pos_a is None or pos_b is None:
            return
        reordered[pos_a], reordered[pos_b] = reordered[pos_b], reordered[pos_a]
        for new_prio, item in enumerate(reordered):
            db.set_priority(item.id, new_prio)
        self.refresh_dictionaries()

    def _move_dict(self, dicts: list[DictionaryInfo], idx: int, delta: int) -> None:
        self._move_dict_in_group(dicts, dicts, idx, delta)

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

        self._tasks.submit(_work, _ok, _err, key="dict_op")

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

        self._tasks.submit(_work, _ok, _err, key="dict_op")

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

        self._tasks.submit(_work, _ok, _err, key="dict_op")
