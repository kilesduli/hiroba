"""CLI / module entry point for Hiroba (`python -m hiroba` or `hiroba`)."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import urllib.request

from hiroba.config import AppConfig

APP_ID = "io.github.hiroba.App"
APP_OBJECT_PATH = "/io/github/hiroba/App"


def _dispatch_remote_action(action: str) -> bool:
    """Fast-path dispatch to an already-running Hiroba instance via D-Bus or HTTP bridge."""
    # 1. Primary: D-Bus org.gtk.Actions.Activate on io.github.hiroba.App (<20ms)
    try:
        import gi

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        # Check if io.github.hiroba.App is currently owned on session bus
        owner_var = conn.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "NameHasOwner",
            GLib.Variant("(s)", (APP_ID,)),
            GLib.VariantType("(b)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        if owner_var.unpack()[0]:
            conn.call_sync(
                APP_ID,
                APP_OBJECT_PATH,
                "org.gtk.Actions",
                "Activate",
                GLib.Variant("(sava{sv})", (action, [], {})),
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            return True
    except Exception:
        pass

    # 2. Secondary fallback: local HTTP bridge POST /api/action
    try:
        cfg = AppConfig.load()
        if cfg.bridge_enabled:
            headers = {"Content-Type": "application/json"}
            if cfg.bridge_token:
                headers["X-Hiroba-Token"] = cfg.bridge_token
            req = urllib.request.Request(
                f"http://{cfg.bridge_host}:{cfg.bridge_port}/api/action",
                data=json.dumps({"action": action}).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                if resp.status == 200:
                    return True
    except Exception:
        pass

    return False


def main(argv: list[str] | None = None) -> int:
    """Launch Hiroba or trigger a global-shortcut action on a running instance."""
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser(
        prog="hiroba",
        description="Hiroba — Compact GTK4 Anki Lapis card maker with Yomitan/MDX, LLM, OCR, tray, and global shortcuts.",
    )
    parser.add_argument(
        "--background",
        "--minimized",
        action="store_true",
        dest="start_minimized",
        help="Start directly minimized in the system tray (background resident mode).",
    )
    parser.add_argument(
        "--trigger",
        choices=["toggle-window", "clipboard-text", "ocr-screenshot", "ocr-clipboard", "open-settings", "quit"],
        default=None,
        help="Trigger an action on the running Hiroba instance (used by global shortcuts).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable DEBUG logging (equivalent to HIROBA_DEBUG=1).",
    )
    parser.add_argument(
        "--setup-deps",
        action="store_true",
        help="Run the one-click Python dependency & NLTK data installer (`hiroba-setup`).",
    )
    args, remaining = parser.parse_known_args(raw_argv)

    if args.setup_deps:
        from hiroba.setup_deps import main as setup_main

        return int(setup_main(remaining))

    if args.trigger:
        if _dispatch_remote_action(args.trigger):
            return 0
        if args.trigger == "quit":
            return 0

    from hiroba.logging_utils import setup_logging

    setup_logging(logging.DEBUG if args.debug else None)
    from hiroba.app import HirobaApplication

    app = HirobaApplication(
        start_minimized=args.start_minimized,
        initial_action=args.trigger,
    )
    try:
        return int(app.run([sys.argv[0], *remaining]))
    except KeyboardInterrupt:
        try:
            app.quit_app()
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
