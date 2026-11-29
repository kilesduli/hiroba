"""Live processing log viewer window for Hiroba."""

from __future__ import annotations

from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from hiroba.logging_utils import get_log_buffer


class LogWindow(Adw.Window):
    """Compact live log viewer showing lookup, segmentation, MDX, OCR, audio, and LLM logs."""

    def __init__(self, transient_for: Gtk.Window | None = None) -> None:
        super().__init__(transient_for=transient_for)
        self.set_title("Hiroba 处理日志")
        self.set_default_size(640, 420)
        self.set_size_request(420, 280)

        self._buffer_handler = get_log_buffer()
        self._toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_title_widget(
            Adw.WindowTitle(title="处理日志", subtitle="实时查看分词、MDX/Yomitan、OCR、音频与 AI 处理细节")
        )

        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic")
        copy_btn.set_tooltip_text("复制全部日志")
        copy_btn.connect("clicked", lambda *_: self._copy_all())
        header.pack_end(copy_btn)

        clear_btn = Gtk.Button(icon_name="edit-clear-all-symbolic")
        clear_btn.set_tooltip_text("清空日志")
        clear_btn.connect("clicked", lambda *_: self._clear_all())
        header.pack_end(clear_btn)

        toolbar_view.add_top_bar(header)

        self.text_view = Gtk.TextView()
        self.text_view.set_editable(False)
        self.text_view.set_cursor_visible(False)
        self.text_view.set_monospace(True)
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text_view.set_top_margin(8)
        self.text_view.set_bottom_margin(8)
        self.text_view.set_left_margin(10)
        self.text_view.set_right_margin(10)

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_vexpand(True)
        self.scrolled.set_hexpand(True)
        self.scrolled.set_child(self.text_view)
        toolbar_view.set_content(self.scrolled)

        self._toast_overlay.set_child(toolbar_view)
        self.set_content(self._toast_overlay)

        # Load existing log history
        existing = self._buffer_handler.get_lines()
        if existing:
            self.text_view.get_buffer().set_text("\n".join(existing) + "\n")
            GLib.idle_add(self._scroll_to_bottom)

        self._buffer_handler.add_listener(self._on_new_log_line)
        self.connect("close-request", self._on_close)

    def _on_new_log_line(self, line: str) -> None:
        GLib.idle_add(self._append_line_main_thread, line)

    def _append_line_main_thread(self, line: str) -> bool:
        buf = self.text_view.get_buffer()
        end_iter = buf.get_end_iter()
        buf.insert(end_iter, line + "\n")
        self._scroll_to_bottom()
        return False

    def _scroll_to_bottom(self) -> bool:
        vadj = self.scrolled.get_vadjustment()
        vadj.set_value(vadj.get_upper())
        return False

    def _copy_all(self) -> None:
        buf = self.text_view.get_buffer()
        txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(txt)
            self._toast_overlay.add_toast(Adw.Toast.new("已复制日志到剪贴板"))

    def _clear_all(self) -> None:
        self._buffer_handler.clear()
        self.text_view.get_buffer().set_text("")
        self._toast_overlay.add_toast(Adw.Toast.new("日志已清空"))

    def _on_close(self, *_args: Any) -> bool:
        self._buffer_handler.remove_listener(self._on_new_log_line)
        return False
