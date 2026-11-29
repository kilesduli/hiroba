"""Native D-Bus StatusNotifierItem (SNI) + DBusMenu tray icon for GTK4 on Wayland/X11.

Works natively on GNOME (with AppIndicator / KStatusNotifierItem extension),
KDE Plasma, Sway/Waybar, Hyprland, XFCE, etc., without loading GTK3 or external
tray libraries.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

logger = logging.getLogger(__name__)

SNI_OBJECT_PATH = "/StatusNotifierItem"
MENU_OBJECT_PATH = "/MenuBar"
WATCHER_BUS_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_OBJECT_PATH = "/StatusNotifierWatcher"
WATCHER_INTERFACE = "org.kde.StatusNotifierWatcher"

_SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
  </interface>
</node>
"""

_DBUSMENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{sv})"/>
      <arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg name="revision" type="u"/>
      <arg name="parent" type="i"/>
    </signal>
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
  </interface>
</node>
"""

_INSTANCE_COUNTER = 0


def build_hiroba_argb_pixmap(size: int = 32) -> tuple[int, int, bytes]:
    """Render a crisp Hiroba 'H' rounded badge icon as big-endian ARGB32 bytes."""
    from PIL import Image, ImageDraw

    scale = 4
    hi = size * scale
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(hi * 0.06)
    radius = int(hi * 0.26)
    # Indigo-slate rounded square background matching Hiroba theme
    draw.rounded_rectangle(
        [pad, pad, hi - pad - 1, hi - pad - 1],
        radius=radius,
        fill=(53, 99, 178, 255),
        outline=(255, 255, 255, 45),
        width=max(2, scale),
    )

    # Crisp geometric white 'H' glyph (perfectly sharp at 22px / 32px)
    x_left = int(hi * 0.27)
    x_right = int(hi * 0.73)
    y_top = int(hi * 0.24)
    y_bot = int(hi * 0.76)
    stroke = max(4, int(hi * 0.13))
    mid_y = (y_top + y_bot) // 2

    # Left vertical pillar
    draw.rounded_rectangle(
        [x_left, y_top, x_left + stroke, y_bot],
        radius=stroke // 3,
        fill=(255, 255, 255, 255),
    )
    # Right vertical pillar
    draw.rounded_rectangle(
        [x_right - stroke, y_top, x_right, y_bot],
        radius=stroke // 3,
        fill=(255, 255, 255, 255),
    )
    # Crossbar
    draw.rectangle(
        [x_left + stroke // 2, mid_y - stroke // 2, x_right - stroke // 2, mid_y + stroke // 2],
        fill=(255, 255, 255, 255),
    )

    small = img.resize((size, size), Image.Resampling.LANCZOS)
    rgba = small.tobytes()
    # Convert RGBA -> network-order ARGB (A, R, G, B) per StatusNotifierItem spec
    argb = bytearray(len(rgba))
    for i in range(0, len(rgba), 4):
        argb[i] = rgba[i + 3]      # A
        argb[i + 1] = rgba[i]      # R
        argb[i + 2] = rgba[i + 1]  # G
        argb[i + 3] = rgba[i + 2]  # B
    return size, size, bytes(argb)


class StatusNotifierTray:
    """GNOME/KDE/Wayland top-bar tray icon via org.kde.StatusNotifierItem."""

    MENU_TOGGLE = 1
    MENU_SEP_1 = 2
    MENU_CLIP_TEXT = 3
    MENU_OCR_SCREEN = 4
    MENU_OCR_CLIP = 5
    MENU_SETTINGS = 6
    MENU_SEP_2 = 7
    MENU_QUIT = 8

    def __init__(
        self,
        *,
        app_id: str = "hiroba",
        title: str = "Hiroba",
        tooltip: str = "Hiroba · Anki Lapis 制卡（点击显示/隐藏）",
        on_toggle: Callable[[], None] | None = None,
        on_clipboard_text: Callable[[], None] | None = None,
        on_screenshot_ocr: Callable[[], None] | None = None,
        on_clipboard_ocr: Callable[[], None] | None = None,
        on_settings: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
    ) -> None:
        global _INSTANCE_COUNTER
        _INSTANCE_COUNTER += 1

        self.app_id = app_id
        self.title = title
        self.tooltip = tooltip
        self._on_toggle = on_toggle
        self._on_clipboard_text = on_clipboard_text
        self._on_screenshot_ocr = on_screenshot_ocr
        self._on_clipboard_ocr = on_clipboard_ocr
        self._on_settings = on_settings
        self._on_quit = on_quit

        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-{_INSTANCE_COUNTER}"
        self._conn: Gio.DBusConnection | None = None
        self._sni_reg_id: int = 0
        self._menu_reg_id: int = 0
        self._name_owner_id: int = 0
        self._watcher_id: int = 0
        self._menu_revision: int = 1
        self._started: bool = False
        self._pixmap: tuple[int, int, bytes] = build_hiroba_argb_pixmap(32)

    @property
    def is_running(self) -> bool:
        return self._started

    def start(self) -> bool:
        """Export D-Bus objects and register with org.kde.StatusNotifierWatcher."""
        if self._started:
            return True
        try:
            self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cannot connect to session D-Bus for tray icon: %s", exc)
            return False

        sni_info = Gio.DBusNodeInfo.new_for_xml(_SNI_XML).interfaces[0]
        menu_info = Gio.DBusNodeInfo.new_for_xml(_DBUSMENU_XML).interfaces[0]

        try:
            self._sni_reg_id = self._conn.register_object(
                SNI_OBJECT_PATH,
                sni_info,
                self._on_sni_method_call,
                self._on_sni_get_property,
                None,
            )
            self._menu_reg_id = self._conn.register_object(
                MENU_OBJECT_PATH,
                menu_info,
                self._on_menu_method_call,
                self._on_menu_get_property,
                None,
            )
            self._name_owner_id = Gio.bus_own_name_on_connection(
                self._conn,
                self._bus_name,
                Gio.BusNameOwnerFlags.NONE,
                self._on_name_acquired,
                None,
            )
            self._watcher_id = Gio.bus_watch_name_on_connection(
                self._conn,
                WATCHER_BUS_NAME,
                Gio.BusNameWatcherFlags.NONE,
                self._on_watcher_appeared,
                None,
            )
            self._started = True
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to register StatusNotifierItem tray: %s", exc)
            self.stop()
            return False

    def stop(self) -> None:
        """Unregister D-Bus objects and release bus name."""
        if self._watcher_id:
            Gio.bus_unwatch_name(self._watcher_id)
            self._watcher_id = 0
        if self._name_owner_id:
            Gio.bus_unown_name(self._name_owner_id)
            self._name_owner_id = 0
        if self._conn is not None:
            if self._sni_reg_id:
                self._conn.unregister_object(self._sni_reg_id)
                self._sni_reg_id = 0
            if self._menu_reg_id:
                self._conn.unregister_object(self._menu_reg_id)
                self._menu_reg_id = 0
        self._started = False

    def _on_name_acquired(self, _conn: Gio.DBusConnection, _name: str) -> None:
        self._register_with_watcher()

    def _on_watcher_appeared(self, _conn: Gio.DBusConnection, _name: str, _owner: str) -> None:
        self._register_with_watcher()

    def _register_with_watcher(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.call(
                WATCHER_BUS_NAME,
                WATCHER_OBJECT_PATH,
                WATCHER_INTERFACE,
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._bus_name,)),
                None,
                Gio.DBusCallFlags.NONE,
                3000,
                None,
                self._on_register_done,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("StatusNotifierWatcher registration skipped: %s", exc)

    def _on_register_done(self, conn: Gio.DBusConnection, res: Gio.AsyncResult) -> None:
        try:
            conn.call_finish(res)
            logger.info("Registered Hiroba tray icon (%s) with StatusNotifierWatcher", self._bus_name)
        except GLib.Error as exc:
            logger.debug("StatusNotifierWatcher not available: %s", exc)

    # ------------------------------------------------------------------
    # org.kde.StatusNotifierItem handlers
    # ------------------------------------------------------------------

    def _on_sni_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop_name: str,
    ) -> GLib.Variant | None:
        if prop_name == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if prop_name == "Id":
            return GLib.Variant("s", self.app_id)
        if prop_name == "Title":
            return GLib.Variant("s", self.title)
        if prop_name == "Status":
            return GLib.Variant("s", "Active")
        if prop_name == "WindowId":
            return GLib.Variant("i", 0)
        if prop_name in ("IconThemePath", "IconName", "OverlayIconName", "AttentionIconName", "AttentionMovieName"):
            return GLib.Variant("s", "")
        if prop_name == "IconPixmap":
            return GLib.Variant("a(iiay)", [self._pixmap])
        if prop_name in ("OverlayIconPixmap", "AttentionIconPixmap"):
            return GLib.Variant("a(iiay)", [])
        if prop_name == "ToolTip":
            return GLib.Variant("(sa(iiay)ss)", ("", [], self.title, self.tooltip))
        if prop_name == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop_name == "Menu":
            return GLib.Variant("o", MENU_OBJECT_PATH)
        return None

    def _on_sni_method_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method_name: str,
        _params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method_name in ("Activate", "SecondaryActivate"):
            if self._on_toggle is not None:
                GLib.idle_add(lambda: (self._on_toggle(), False)[1])  # type: ignore[misc]
        invocation.return_value(None)

    # ------------------------------------------------------------------
    # com.canonical.dbusmenu handlers
    # ------------------------------------------------------------------

    def _menu_items_map(self) -> dict[int, dict[str, GLib.Variant]]:
        return {
            self.MENU_TOGGLE: {
                "label": GLib.Variant("s", "显示 / 隐藏 Hiroba"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            },
            self.MENU_SEP_1: {
                "type": GLib.Variant("s", "separator"),
                "visible": GLib.Variant("b", True),
            },
            self.MENU_CLIP_TEXT: {
                "label": GLib.Variant("s", "剪贴板文本取词"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            },
            self.MENU_OCR_SCREEN: {
                "label": GLib.Variant("s", "截图 OCR 取词"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            },
            self.MENU_OCR_CLIP: {
                "label": GLib.Variant("s", "剪贴板图片 OCR"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            },
            self.MENU_SETTINGS: {
                "label": GLib.Variant("s", "设置..."),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            },
            self.MENU_SEP_2: {
                "type": GLib.Variant("s", "separator"),
                "visible": GLib.Variant("b", True),
            },
            self.MENU_QUIT: {
                "label": GLib.Variant("s", "退出 Hiroba"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            },
        }

    def _build_layout_tuple(self, parent_id: int) -> tuple[int, dict[str, GLib.Variant], list[GLib.Variant]]:
        items = self._menu_items_map()
        if parent_id == 0:
            children = [
                GLib.Variant("(ia{sv}av)", (item_id, props, []))
                for item_id, props in items.items()
            ]
            return (0, {"children-display": GLib.Variant("s", "submenu")}, children)
        props = items.get(parent_id, {})
        return (parent_id, props, [])

    def _on_menu_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop_name: str,
    ) -> GLib.Variant | None:
        if prop_name == "Version":
            return GLib.Variant("u", 3)
        if prop_name == "TextDirection":
            return GLib.Variant("s", "ltr")
        if prop_name == "Status":
            return GLib.Variant("s", "normal")
        if prop_name == "IconThemePath":
            return GLib.Variant("as", [])
        return None

    def _dispatch_menu_click(self, item_id: int) -> None:
        cb_map: dict[int, Callable[[], None] | None] = {
            self.MENU_TOGGLE: self._on_toggle,
            self.MENU_CLIP_TEXT: self._on_clipboard_text,
            self.MENU_OCR_SCREEN: self._on_screenshot_ocr,
            self.MENU_OCR_CLIP: self._on_clipboard_ocr,
            self.MENU_SETTINGS: self._on_settings,
            self.MENU_QUIT: self._on_quit,
        }
        cb = cb_map.get(item_id)
        if cb is not None:
            GLib.idle_add(lambda fn=cb: (fn(), False)[1])

    def _on_menu_method_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method_name: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method_name == "GetLayout":
            parent_id, _depth, _prop_names = params.unpack()
            layout_tuple = self._build_layout_tuple(int(parent_id))
            invocation.return_value(
                GLib.Variant("(u(ia{sv}av))", (self._menu_revision, layout_tuple))
            )
            return

        if method_name == "GetGroupProperties":
            ids, _prop_names = params.unpack()
            items = self._menu_items_map()
            out = [(int(i), items[int(i)]) for i in ids if int(i) in items]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (out,)))
            return

        if method_name == "GetProperty":
            item_id, name = params.unpack()
            props = self._menu_items_map().get(int(item_id), {})
            val = props.get(name, GLib.Variant("s", ""))
            invocation.return_value(GLib.Variant("(v)", (val,)))
            return

        if method_name == "Event":
            item_id, event_id, _data, _ts = params.unpack()
            if event_id == "clicked":
                self._dispatch_menu_click(int(item_id))
            invocation.return_value(None)
            return

        if method_name == "EventGroup":
            events = params.unpack()[0]
            for item_id, event_id, _data, _ts in events:
                if event_id == "clicked":
                    self._dispatch_menu_click(int(item_id))
            invocation.return_value(GLib.Variant("(ai)", ([],)))
            return

        if method_name == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
            return

        if method_name == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
            return

        invocation.return_value(None)
