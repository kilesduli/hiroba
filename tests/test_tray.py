"""Tests for Hiroba native D-Bus StatusNotifierItem tray icon & background resident mode."""

from __future__ import annotations

import threading
import unittest
from typing import Any

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

from hiroba.tray import (
    MENU_OBJECT_PATH,
    SNI_OBJECT_PATH,
    StatusNotifierTray,
    build_hiroba_argb_pixmap,
)


def _run_while_pumping(fn: Any) -> Any:
    """Execute blocking D-Bus client calls on a thread while main thread services GLib events."""
    ctx = GLib.MainContext.default()
    result_box: dict[str, Any] = {}
    done = threading.Event()

    def _worker() -> None:
        try:
            result_box["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            result_box["error"] = exc
        finally:
            done.set()
            ctx.wakeup()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    while not done.is_set():
        ctx.iteration(True)
    # Drain any GLib.idle_add callbacks queued by D-Bus handlers
    for _ in range(10):
        if not ctx.pending():
            break
        ctx.iteration(False)
    t.join(timeout=2.0)

    if "error" in result_box:
        raise result_box["error"]
    return result_box.get("value")


class TestStatusNotifierTray(unittest.TestCase):
    def test_hiroba_argb_pixmap_dimensions_and_non_empty(self) -> None:
        w, h, data = build_hiroba_argb_pixmap(32)
        self.assertEqual((w, h), (32, 32))
        self.assertEqual(len(data), 32 * 32 * 4)
        # Non-transparent pixels exist in the center
        center = (16 * 32 + 16) * 4
        self.assertEqual(data[center], 255)

    def test_live_dbus_sni_properties_and_dbusmenu_layout(self) -> None:
        events: list[str] = []
        tray = StatusNotifierTray(
            on_toggle=lambda: events.append("toggle"),
            on_screenshot_ocr=lambda: events.append("ocr"),
            on_clipboard_ocr=lambda: events.append("clip"),
            on_settings=lambda: events.append("settings"),
            on_quit=lambda: events.append("quit"),
        )
        started = tray.start()
        if not started:
            self.skipTest("Session D-Bus unavailable in test environment")

        try:
            def _client_checks() -> dict[str, Any]:
                conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
                props_proxy = Gio.DBusProxy.new_sync(
                    conn,
                    Gio.DBusProxyFlags.NONE,
                    None,
                    tray._bus_name,
                    SNI_OBJECT_PATH,
                    "org.freedesktop.DBus.Properties",
                    None,
                )
                title = props_proxy.call_sync(
                    "Get",
                    GLib.Variant("(ss)", ("org.kde.StatusNotifierItem", "Title")),
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                ).unpack()[0]
                pixmaps = props_proxy.call_sync(
                    "Get",
                    GLib.Variant("(ss)", ("org.kde.StatusNotifierItem", "IconPixmap")),
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                ).unpack()[0]

                menu_proxy = Gio.DBusProxy.new_sync(
                    conn,
                    Gio.DBusProxyFlags.NONE,
                    None,
                    tray._bus_name,
                    MENU_OBJECT_PATH,
                    "com.canonical.dbusmenu",
                    None,
                )
                revision, root = menu_proxy.call_sync(
                    "GetLayout",
                    GLib.Variant("(iias)", (0, -1, [])),
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                ).unpack()

                sni_proxy = Gio.DBusProxy.new_sync(
                    conn,
                    Gio.DBusProxyFlags.NONE,
                    None,
                    tray._bus_name,
                    SNI_OBJECT_PATH,
                    "org.kde.StatusNotifierItem",
                    None,
                )
                sni_proxy.call_sync(
                    "Activate",
                    GLib.Variant("(ii)", (0, 0)),
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                )
                menu_proxy.call_sync(
                    "Event",
                    GLib.Variant(
                        "(isvu)",
                        (StatusNotifierTray.MENU_QUIT, "clicked", GLib.Variant("s", ""), 0),
                    ),
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                )
                return {
                    "title": title,
                    "pixmaps": pixmaps,
                    "revision": revision,
                    "root": root,
                }

            out = _run_while_pumping(_client_checks)
            self.assertEqual(out["title"], "Hiroba")
            self.assertEqual(len(out["pixmaps"]), 1)
            self.assertEqual((out["pixmaps"][0][0], out["pixmaps"][0][1]), (32, 32))

            self.assertGreaterEqual(out["revision"], 1)
            root_id, _root_props, children = out["root"]
            self.assertEqual(root_id, 0)
            self.assertEqual(len(children), 8)
            labels = [c[1].get("label") for c in children if "label" in c[1]]
            self.assertIn("显示 / 隐藏 Hiroba", labels)
            self.assertIn("剪贴板文本取词", labels)
            self.assertIn("退出 Hiroba", labels)
            self.assertIn("toggle", events)
            self.assertIn("quit", events)
        finally:
            tray.stop()


if __name__ == "__main__":
    unittest.main()
