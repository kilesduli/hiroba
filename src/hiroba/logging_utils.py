"""Centralized logging setup and thread-safe in-memory ring buffer for Hiroba."""

from __future__ import annotations

import logging
import os
import re
import threading
from collections import deque
from typing import Callable

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_DATE_FORMAT = "%H:%M:%S"

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on", "debug"})
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE), r"\1***"),
    (re.compile(r'("(?:api[_-]?key|token|authorization)"\s*:\s*")([^"]{6,})(")', re.IGNORECASE), r"\1***\3"),
)


def redact_secrets(text: str) -> str:
    """Mask bearer tokens and JSON API keys in formatted log lines."""
    out = text
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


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


class RedactingFormatter(logging.Formatter):
    """Logging formatter that masks bearer tokens and JSON API secrets."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


class HirobaLogBuffer(logging.Handler):
    """Thread-safe ring-buffer logging handler powering Hiroba's live Log Viewer."""

    def __init__(self, maxlen: int = 800) -> None:
        super().__init__(level=logging.DEBUG)
        self._lock = threading.Lock()
        self._lines: deque[str] = deque(maxlen=maxlen)
        self._listeners: list[Callable[[str], None]] = []
        self.setFormatter(RedactingFormatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))

    def _format_and_append(
        self, record: logging.LogRecord
    ) -> tuple[str | None, list[Callable[[str], None]]]:
        try:
            line = self.format(record)
        except Exception:
            self.handleError(record)
            return None, []
        with self._lock:
            self._lines.append(line)
            return line, list(self._listeners)

    def handle(self, record: logging.LogRecord) -> bool:
        """Append record under Handler.lock, then notify listeners outside Handler.lock."""
        if not self.filter(record):
            return False
        self.acquire()
        try:
            line, listeners = self._format_and_append(record)
        finally:
            self.release()

        if line is not None:
            for cb in listeners:
                try:
                    cb(line)
                except Exception:
                    pass
        return True

    def emit(self, record: logging.LogRecord) -> None:
        self._format_and_append(record)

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
    if not _SETUP_DONE or _GLOBAL_LOG_BUFFER not in root.handlers:
        if not root.handlers:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(RedactingFormatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
            root.addHandler(stream_handler)
        if _GLOBAL_LOG_BUFFER not in root.handlers:
            root.addHandler(_GLOBAL_LOG_BUFFER)
        _SETUP_DONE = True
    # Keep third-party libraries at WARNING when HIROBA_DEBUG=1 so they don't flood the ring buffer
    root.setLevel(max(eff_level, logging.WARNING))
    logging.getLogger("hiroba").setLevel(eff_level)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    return _GLOBAL_LOG_BUFFER
