"""Centralized logging setup and thread-safe in-memory ring buffer for Hiroba."""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from typing import Callable

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_DATE_FORMAT = "%H:%M:%S"

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on", "debug"})


def resolve_log_level(default: int = logging.INFO) -> int:
    """Resolve effective log level from HIROBA_LOG_LEVEL / HIROBA_DEBUG env vars."""
    level_name = os.environ.get("HIROBA_LOG_LEVEL", "").strip().upper()
    if level_name:
        resolved = getattr(logging, level_name, None)
        if isinstance(resolved, int):
            return resolved

    debug_flag = os.environ.get("HIROBA_DEBUG", "").strip().lower()
    if debug_flag in _TRUTHY_ENV_VALUES:
        return logging.DEBUG

    return default


class HirobaLogBuffer(logging.Handler):
    """Thread-safe ring-buffer logging handler powering Hiroba's live Log Viewer."""

    def __init__(self, maxlen: int = 800) -> None:
        super().__init__(level=logging.DEBUG)
        self._lock = threading.Lock()
        self._lines: deque[str] = deque(maxlen=maxlen)
        self._listeners: list[Callable[[str], None]] = []
        self.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:
            return
        with self._lock:
            self._lines.append(line)
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(line)
            except Exception:
                pass

    def get_lines(self) -> list[str]:
        with self._lock:
            return list(self._lines)

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()

    def add_listener(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def remove_listener(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb in self._listeners:
                self._listeners.remove(cb)


_GLOBAL_LOG_BUFFER = HirobaLogBuffer()
_SETUP_DONE = False


def get_log_buffer() -> HirobaLogBuffer:
    """Return the singleton HirobaLogBuffer attached to root/hiroba loggers."""
    return _GLOBAL_LOG_BUFFER


def setup_logging(level: int | None = None) -> HirobaLogBuffer:
    """Configure console + in-app ring-buffer logging once."""
    global _SETUP_DONE
    eff_level = resolve_log_level() if level is None else level
    root = logging.getLogger()
    if not _SETUP_DONE:
        if not root.handlers:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
            root.addHandler(stream_handler)
        if _GLOBAL_LOG_BUFFER not in root.handlers:
            root.addHandler(_GLOBAL_LOG_BUFFER)
        _SETUP_DONE = True
    root.setLevel(eff_level)
    logging.getLogger("hiroba").setLevel(eff_level)
    # Keep noisy third-party HTTP libraries quiet at WARNING
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    return _GLOBAL_LOG_BUFFER
