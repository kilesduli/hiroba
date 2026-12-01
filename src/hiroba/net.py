"""Shared networking, priority-order, atomic file write, and cache-pruning utilities."""

from __future__ import annotations

import ipaddress
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


def is_local_url(url: str) -> bool:
    """Return True if ``url`` points to a local loopback host."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def is_safe_public_http_url(url: str) -> bool:
    """Return True if ``url`` is an http(s) URL that does not target loopback/private IPs."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in _LOOPBACK_HOSTS or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        pass
    return True


def normalize_priority_order(
    order: Iterable[str] | None,
    default_order: Iterable[str],
) -> list[str]:
    """Normalize a user-configured priority list against canonical default IDs."""
    defaults = list(default_order)
    valid = set(defaults)
    out: list[str] = []
    for item in order or []:
        key = str(item).strip().lower()
        if key in valid and key not in out:
            out.append(key)
    for item in defaults:
        if item not in out:
            out.append(item)
    return out


def create_http_session(pool_maxsize: int = 8) -> requests.Session:
    """Create a pooled ``requests.Session`` with keep-alive adapters."""
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_maxsize, pool_maxsize=pool_maxsize)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def atomic_write_bytes(path: Path, data: bytes) -> Path:
    """Write ``data`` to ``path`` atomically via a sibling temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def prune_cache_dir(
    directory: Path,
    *,
    max_files: int = 500,
    max_bytes: int = 128 * 1024 * 1024,
    max_age_seconds: float | None = 30 * 86400,
) -> int:
    """Prune oldest files in ``directory`` exceeding age, count, or total-size limits."""
    if not directory.is_dir():
        return 0
    now = time.time()
    entries: list[tuple[float, int, Path]] = []
    for child in directory.iterdir():
        try:
            if not child.is_file() or child.name.startswith("."):
                continue
            st = child.stat()
            entries.append((st.st_mtime, st.st_size, child))
        except OSError:
            continue

    removed = 0
    kept: list[tuple[float, int, Path]] = []
    for mtime, size, p in entries:
        if max_age_seconds is not None and (now - mtime) > max_age_seconds:
            try:
                p.unlink(missing_ok=True)
                removed += 1
            except OSError:
                kept.append((mtime, size, p))
        else:
            kept.append((mtime, size, p))

    # Sort oldest-first for count/size eviction
    kept.sort(key=lambda item: item[0])
    total_bytes = sum(item[1] for item in kept)
    total_files = len(kept)
    idx = 0
    while idx < len(kept) and (total_files > max_files or total_bytes > max_bytes):
        _mtime, size, p = kept[idx]
        idx += 1
        try:
            p.unlink(missing_ok=True)
            removed += 1
            total_files -= 1
            total_bytes -= size
        except OSError:
            continue
    return removed
