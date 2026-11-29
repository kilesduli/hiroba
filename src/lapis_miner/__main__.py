"""CLI / module entry point for Lapis Miner (`python -m lapis_miner`)."""

from __future__ import annotations

import logging
import sys

from lapis_miner.app import LapisMinerApplication


def main(argv: list[str] | None = None) -> int:
    """Launch the Lapis Miner GTK4 + Libadwaita desktop application."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    app = LapisMinerApplication()
    return int(app.run(argv if argv is not None else sys.argv))


if __name__ == "__main__":
    raise SystemExit(main())
