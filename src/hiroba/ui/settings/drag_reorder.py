"""Shared GTK4 drag-and-drop list reordering utilities for Hiroba SettingsWindow."""

from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GObject, Gtk


def reorder_id_list(items: list[str], src_id: str, dst_id: str) -> list[str]:
    """Return a new list with ``src_id`` moved before or after ``dst_id`` depending on drag direction."""
    if src_id == dst_id or src_id not in items or dst_id not in items:
        return list(items)
    new_list = [x for x in items if x != src_id]
    dst_idx = new_list.index(dst_id)
    if items.index(src_id) < items.index(dst_id):
        new_list.insert(dst_idx + 1, src_id)
    else:
        new_list.insert(dst_idx, src_id)
    return new_list


def attach_drag_reorder(
    row: Adw.ActionRow,
    item_id: str,
    group_tag: str,
    on_reorder: Callable[[str, str], None],
) -> Gtk.Image:
    """Attach GTK4 drag-and-drop reordering to ``row`` and return its prefix drag-handle widget."""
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
