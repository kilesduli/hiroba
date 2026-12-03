"""Unit tests for Hiroba in-window shortcuts, clipboard text capture, and GNOME global hotkeys."""

from __future__ import annotations

import json
import subprocess
import unittest
import urllib.request

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw

from hiroba.bridge import BridgeServer
from hiroba.config import AppConfig
from hiroba.hotkeys import (
    GNOME_CUSTOM_BASE_PATH,
    GNOME_MEDIA_KEYS_SCHEMA,
    GnomeGlobalShortcutManager,
    format_accel_human,
    is_valid_accel,
)
from hiroba.models import CardType
from hiroba.ui.main_window import MainWindow
from hiroba.ui.services import UIServices
from hiroba.ui.settings_window import SettingsWindow


class _FakeGSettings:
    """In-memory mock for `gsettings` CLI so live desktop settings are never touched."""

    def __init__(self, initial_paths: list[str] | None = None) -> None:
        self.store: dict[tuple[str, str], str] = {}
        init = initial_paths or [f"{GNOME_CUSTOM_BASE_PATH}/custom0/"]
        quoted = ", ".join(f"'{p}'" for p in init)
        self.store[(GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings")] = f"[{quoted}]" if init else "@as []"

    def run(self, cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        op = cmd[1]
        schema = cmd[2]
        key = cmd[3]
        if op == "get":
            val = self.store.get((schema, key), "")
            return subprocess.CompletedProcess(cmd, 0, stdout=val + "\n", stderr="")
        if op == "set":
            self.store[(schema, key)] = cmd[4]
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unknown op")


class TestHotkeysAndShortcuts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        Adw.init()

    def test_format_and_validate_accel(self) -> None:
        self.assertEqual(format_accel_human("<Alt>r"), "Alt+R")
        self.assertEqual(format_accel_human("<Alt><Shift>c"), "Alt+Shift+C")
        self.assertEqual(format_accel_human("<Control>Return"), "Ctrl+Enter")
        self.assertEqual(format_accel_human(""), "未设置")
        self.assertTrue(is_valid_accel("<Alt>r"))
        self.assertTrue(is_valid_accel("<Super><Shift>s"))
        self.assertTrue(is_valid_accel(""))

    def test_gnome_global_shortcuts_preserve_existing_custom0(self) -> None:
        fake = _FakeGSettings([f"{GNOME_CUSTOM_BASE_PATH}/custom0/"])
        mgr = GnomeGlobalShortcutManager(runner=fake.run, which_fn=lambda _: "/usr/bin/gsettings")
        self.assertTrue(mgr.is_supported())

        cfg = AppConfig(
            global_shortcut_clipboard_text="<Alt><Shift>c",
            global_shortcut_ocr_screenshot="<Alt><Shift>s",
            global_shortcut_ocr_clipboard="",  # disabled
            global_shortcut_toggle_window="<Super><Shift>h",
        )
        ok, msg = mgr.apply_shortcuts(cfg)
        self.assertTrue(ok, msg)
        self.assertIn("3", msg)

        # User's existing custom0 MUST remain untouched!
        paths_raw = fake.store[(GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings")]
        self.assertIn("custom0/", paths_raw)
        self.assertIn("hiroba-clipboard-text/", paths_raw)
        self.assertIn("hiroba-ocr-screenshot/", paths_raw)
        self.assertIn("hiroba-toggle-window/", paths_raw)
        self.assertNotIn("hiroba-ocr-clipboard/", paths_raw)

        # Reading back applied bindings matches
        applied = mgr.read_applied_shortcuts()
        self.assertEqual(applied["clipboard-text"], "<Alt><Shift>c")
        self.assertEqual(applied["ocr-screenshot"], "<Alt><Shift>s")
        self.assertEqual(applied["toggle-window"], "<Super><Shift>h")

        # Removing Hiroba shortcuts leaves custom0 intact
        ok_rm, msg_rm = mgr.remove_all_shortcuts()
        self.assertTrue(ok_rm, msg_rm)
        self.assertEqual(
            fake.store[(GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings")],
            f"['{GNOME_CUSTOM_BASE_PATH}/custom0/']",
        )

    def test_clipboard_text_capture_and_custom_shortcut_persistence(self) -> None:
        def sync_run(fn, on_success=None, on_error=None):
            try:
                res = fn()
            except Exception as exc:  # noqa: BLE001
                if on_error:
                    on_error(exc)
            else:
                if on_success:
                    on_success(res)

        cfg = AppConfig()
        services = UIServices(
            config=cfg,
            clipboard_text_fn=lambda: "私は中国人です。",
            audio_detect_fn=lambda _cfg: {},
            run_async=sync_run,
        )
        win = MainWindow(services=services, auto_refresh_anki=False)
        try:
            self.assertIn("Alt+R", win.clear_btn.get_tooltip_text() or "")
            win.trigger_clipboard_text_capture()
            buf = win.sentence_view.get_buffer()
            sent_txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
            self.assertEqual(sent_txt, "私は中国人です。")
            self.assertEqual(win.get_card_type(), CardType.SENTENCE)
            self.assertTrue(win.sentence_tokens_revealer.get_reveal_child())

            # SettingsWindow shortcut editing persists to config and reloads MainWindow tooltips
            sw = SettingsWindow(services=services, transient_for=win)
            try:
                self.assertEqual(sw._shortcut_values.get("shortcut_undo_add"), "<Control>z")
                sw._shortcut_values["shortcut_clear"] = "<Control>BackSpace"
                sw._shortcut_values["shortcut_undo_add"] = "<Control><Shift>z"
                sw._shortcut_values["global_shortcut_clipboard_text"] = "<Super>c"
                updated = sw.apply_to_config()
                self.assertEqual(updated.shortcut_clear, "<Control>BackSpace")
                self.assertEqual(updated.shortcut_undo_add, "<Control><Shift>z")
                self.assertEqual(updated.global_shortcut_clipboard_text, "<Super>c")
                win.reload_shortcuts()
                self.assertIn("Ctrl+Backspace", win.clear_btn.get_tooltip_text() or "")
                self.assertIn("Ctrl+Shift+Z", win.undo_btn.get_tooltip_text() or "")
            finally:
                sw.destroy()
        finally:
            win.destroy()

    def test_bridge_action_endpoint(self) -> None:
        received: list[str] = []

        def handle_action(act: str) -> bool:
            if act in ("clipboard-text", "ocr-screenshot"):
                received.append(act)
                return True
            return False

        bridge = BridgeServer(host="127.0.0.1", port=0, on_action=handle_action)
        bridge.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{bridge.port}/api/action",
                data=json.dumps({"action": "clipboard-text"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertEqual(received, ["clipboard-text"])
        finally:
            bridge.stop()


if __name__ == "__main__":
    unittest.main()
