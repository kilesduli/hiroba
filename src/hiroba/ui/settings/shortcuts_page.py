"""In-window and GNOME global keyboard shortcuts preference page."""

from __future__ import annotations

import logging

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk

from hiroba.config import AppConfig
from hiroba.hotkeys import (
    GLOBAL_SHORTCUT_SPECS,
    GnomeGlobalShortcutManager,
    format_accel_human,
)

logger = logging.getLogger(__name__)


class SettingsShortcutsMixin:
    """Keyboard shortcut recorder and GNOME gsettings synchronization tab."""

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
        ("shortcut_undo_add", "撤销添加到 Anki", "删除刚添加到 Anki 的卡片并恢复表单内容"),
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

    def _apply_shortcuts_to_config(self, cfg: AppConfig) -> None:
        """Persist recorded in-window and global keyboard shortcuts into ``cfg``."""
        for field_name, accel in self._shortcut_values.items():
            if hasattr(cfg, field_name):
                setattr(cfg, field_name, accel)

    def _apply_global_shortcuts(self) -> None:
        cfg = self.apply_to_config()
        mgr = GnomeGlobalShortcutManager()
        ok, msg = mgr.apply_shortcuts(cfg)
        self.global_sync_row.set_subtitle(f"{'✓' if ok else '✗'} {msg}")
        self._show_toast(msg)

    def _remove_global_shortcuts(self) -> None:
        mgr = GnomeGlobalShortcutManager()
        ok, msg = mgr.remove_all_shortcuts()
        self.global_sync_row.set_subtitle(f"{'✓' if ok else '✗'} {msg}")
        self._show_toast(msg)

    def _reset_default_shortcuts(self) -> None:
        defaults = AppConfig()
        for field_name, btn in self._shortcut_buttons.items():
            val = str(getattr(defaults, field_name, "") or "")
            self._shortcut_values[field_name] = val
            btn.set_active(False)
            btn.set_label(format_accel_human(val))
        self._show_toast("已恢复默认快捷键")
