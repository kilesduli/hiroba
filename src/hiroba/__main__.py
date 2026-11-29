"""CLI / module entry point for Hiroba (`python -m hiroba` or `hiroba`)."""

from __future__ import annotations

import argparse
import logging
import sys

from hiroba.app import HirobaApplication


def main(argv: list[str] | None = None) -> int:
    """Launch the Hiroba GTK4 + Libadwaita desktop application."""
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser(
        prog="hiroba",
        description="Hiroba — Compact GTK4 Anki Lapis card maker with Yomitan/MDX, LLM, OCR, and tray support.",
    )
    parser.add_argument(
        "--background",
        "--minimized",
        action="store_true",
        dest="start_minimized",
        help="Start directly minimized in the system tray (background resident mode).",
    )
    args, remaining = parser.parse_known_args(raw_argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    app = HirobaApplication(start_minimized=args.start_minimized)
    return int(app.run([sys.argv[0], *remaining]))


if __name__ == "__main__":
    raise SystemExit(main())
