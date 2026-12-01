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
