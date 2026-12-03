"""Unified DictionarySource protocol abstracting Yomitan SQLite and direct-read MDX sources."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, runtime_checkable


@runtime_checkable
class DictionarySource(Protocol):
    """Protocol implemented by dictionary backends (Yomitan SQLite, MDX, custom sources)."""

    @property
    def source_type(self) -> str: ...

    def find_terms_by_expressions(
        self,
        expressions: Iterable[str],
        *,
        language: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def find_terms_by_readings(
        self,
        readings_hira: Iterable[str],
        *,
        language: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def extract_resource(
        self,
        uri: str,
        dictionary_title: str = "",
    ) -> tuple[bytes, str] | None: ...

    def close(self) -> None: ...


class MdxDictionarySource:
    """DictionarySource owning mounted MDX/MDD readers with narrow DB metadata callbacks."""

    source_type: str = "mdx"

    def __init__(
        self,
        db: Any | None = None,
        *,
        list_enabled_mdx: Callable[[str | None], list[tuple[int, str, int, str]]] | None = None,
        get_mutation_version: Callable[[], int] | None = None,
        is_mdx_registered: Callable[[int, str], bool] | None = None,
        is_mdx_path_registered: Callable[[str], bool] | None = None,
    ) -> None:
        if db is not None:
            if list_enabled_mdx is None:
                list_enabled_mdx = db._list_enabled_mdx_metadata
            if get_mutation_version is None:
                get_mutation_version = lambda: db.mutation_version
            if is_mdx_registered is None:
                is_mdx_registered = db._is_mdx_registered
            if is_mdx_path_registered is None:
                is_mdx_path_registered = db._is_mdx_path_registered

        if list_enabled_mdx is None:
            raise ValueError("MdxDictionarySource requires either db or list_enabled_mdx callback")

        self._list_enabled_mdx = list_enabled_mdx
        self._get_mutation_version = get_mutation_version or (lambda: 0)
        self._is_mdx_registered = is_mdx_registered or (lambda _dict_id, _path: True)
        self._is_mdx_path_registered = is_mdx_path_registered or (lambda _path: True)

        # Lock ordering invariant: never acquire MdxDictionarySource._lock while holding DB._lock.
        self._lock = threading.RLock()
        self._mdx_readers: dict[int, Any] = {}
        self._mdd_readers: dict[str, list[Any]] = {}

    @staticmethod
    def _close_quietly(reader: Any) -> None:
        try:
            reader.close()
        except Exception:
            pass

    @staticmethod
    def _normalize_path_key(source_path: str | Path) -> str:
        if not source_path:
            return ""
        try:
            return str(Path(source_path).resolve())
        except OSError:
            return str(source_path)

    def register_reader(self, dict_id: int, reader: Any, *, source_path: str = "") -> None:
        """Cache a newly opened MDXReader for ``dict_id``, closing any superseded reader."""
        to_close: Any = None
        with self._lock:
            if source_path and not self._is_mdx_registered(dict_id, source_path):
                to_close = reader
            else:
                to_close = self._mdx_readers.get(dict_id)
                self._mdx_readers[dict_id] = reader
        if to_close is not None and to_close is not reader:
            self._close_quietly(to_close)
        elif to_close is reader:
            self._close_quietly(reader)

    def evict_dictionary(self, dict_id: int, source_path: str = "") -> None:
        """Remove and close cached MDX/MDD readers associated with a deleted dictionary."""
        to_close: list[Any] = []
        mdd_key = self._normalize_path_key(source_path)
        with self._lock:
            reader = self._mdx_readers.pop(dict_id, None)
            if reader is not None:
                to_close.append(reader)
            if mdd_key and not self._is_mdx_path_registered(mdd_key):
                to_close.extend(self._mdd_readers.pop(mdd_key, []))
        for r in to_close:
            self._close_quietly(r)

    def _get_enabled_mdx_sources(
        self,
        *,
        language: str | None = None,
    ) -> list[tuple[int, str, int, Any]]:
        """Return (dict_id, title, priority, MDXReader) for enabled MDX files."""
        from hiroba.mdx.reader import MDXReader

        lang_filter = (language or "").strip().lower()
        effective_lang = lang_filter if lang_filter in ("ja", "en") else None
        rows = self._list_enabled_mdx(effective_lang)

        sources: list[tuple[int, str, int, Any]] = []
        for dict_id, title, priority, source_path in rows:
            with self._lock:
                reader = self._mdx_readers.get(dict_id)
            if reader is None:
                p = Path(source_path)
                if not p.is_file():
                    continue
                version_before = self._get_mutation_version()
                try:
                    new_reader = MDXReader(p)
                except Exception:
                    continue

                discard_new = False
                with self._lock:
                    existing = self._mdx_readers.get(dict_id)
                    if existing is not None:
                        reader = existing
                        discard_new = True
                    elif (
                        self._get_mutation_version() != version_before
                        and not self._is_mdx_registered(dict_id, source_path)
                    ):
                        # Dictionary was deleted or replaced while opening off-lock.
                        discard_new = True
                    elif not self._is_mdx_registered(dict_id, source_path):
                        discard_new = True
                    else:
                        self._mdx_readers[dict_id] = new_reader
                        reader = new_reader

                if discard_new:
                    self._close_quietly(new_reader)
                    if reader is None:
                        continue
            sources.append((dict_id, title, priority, reader))
        return sources

    def preload_mdx_readers(self) -> int:
        """Eagerly load compact key-block headers for all enabled MDX dictionaries."""
        return len(self._get_enabled_mdx_sources())

    def _get_mdd_readers_for_mdx(self, mdx_path: Path) -> list[Any]:
        """Lazily open sibling ``.mdd`` readers for an MDX dictionary (low-RAM on-demand bisect)."""
        from hiroba.mdx.reader import MDDReader, find_sibling_mdd_files

        key = self._normalize_path_key(mdx_path)
        with self._lock:
            cached = self._mdd_readers.get(key)
        if cached is not None:
            return cached

        version_before = self._get_mutation_version()
        readers: list[Any] = []
        for mdd_path in find_sibling_mdd_files(mdx_path):
            try:
                readers.append(MDDReader(mdd_path))
            except Exception:
                continue

        chosen: list[Any]
        discard_new = False
        with self._lock:
            existing = self._mdd_readers.get(key)
            if existing is not None:
                chosen = existing
                discard_new = True
            elif (
                self._get_mutation_version() != version_before
                and not self._is_mdx_path_registered(key)
            ) or not self._is_mdx_path_registered(key):
                chosen = []
                discard_new = True
            else:
                self._mdd_readers[key] = readers
                chosen = readers

        if discard_new:
            for r in readers:
                self._close_quietly(r)
        return chosen

    @staticmethod
    def _mdx_hit_to_row(
        dict_id: int,
        dict_title: str,
        dict_priority: int,
        seq: int,
        hit: dict[str, Any],
        matched_query: str = "",
    ) -> dict[str, Any]:
        return {
            "id": -((dict_id * 100000) + seq + 1),
            "dict_id": dict_id,
            "dict_title": dict_title,
            "dict_priority": dict_priority,
            "expression": str(hit.get("expression", "")),
            "matched_query": matched_query,
            "reading": str(hit.get("reading", "")),
            "definition_tags": "MDX",
            "rules": "",
            "score": 0,
            "glossary_json": "",
            "mdx_glossary_text": list(hit.get("glossary_text", [])),
            "mdx_glossary_html": str(hit.get("glossary_html", "")),
            "sequence": seq,
            "term_tags": "",
        }

    def find_terms_by_expressions(
        self,
        expressions: Iterable[str],
        *,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        unique = list(dict.fromkeys(e for e in expressions if e))
        if not unique:
            return []
        results: list[dict[str, Any]] = []
        for dict_id, title, priority, reader in self._get_enabled_mdx_sources(language=language):
            seq = 0
            for expr in unique:
                for hit in reader.lookup_exact(expr):
                    results.append(
                        self._mdx_hit_to_row(dict_id, title, priority, seq, hit, matched_query=expr)
                    )
                    seq += 1
        return results

    def find_terms_by_readings(
        self,
        readings_hira: Iterable[str],
        *,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        unique = list(dict.fromkeys(r for r in readings_hira if r))
        if not unique:
            return []
        results: list[dict[str, Any]] = []
        for dict_id, title, priority, reader in self._get_enabled_mdx_sources(language=language):
            seq = 0
            for kana in unique:
                for hit in reader.lookup_by_kana(kana):
                    results.append(
                        self._mdx_hit_to_row(dict_id, title, priority, seq, hit, matched_query=kana)
                    )
                    seq += 1
        return results

    def extract_resource(
        self,
        uri: str,
        dictionary_title: str = "",
    ) -> tuple[bytes, str] | None:
        """Extract binary resource bytes (e.g. MP3 audio) from sibling ``.mdd`` files."""
        raw_uri = (uri or "").strip()
        if not raw_uri:
            return None

        rows = self._list_enabled_mdx(None)

        # Prioritize the exact dictionary that advertised this sound:// URI
        ordered_paths: list[Path] = []
        fallback_paths: list[Path] = []
        for _dict_id, title, _priority, source_path in rows:
            p = Path(source_path)
            if not p.is_file():
                continue
            if dictionary_title and title == dictionary_title:
                ordered_paths.append(p)
            else:
                fallback_paths.append(p)
        ordered_paths.extend(fallback_paths)

        ext = Path(raw_uri.split("#", 1)[0].split("?", 1)[0]).suffix.lower() or ".mp3"
        for mdx_path in ordered_paths:
            for mdd in self._get_mdd_readers_for_mdx(mdx_path):
                data = mdd.lookup_resource(raw_uri)
                if data:
                    return data, ext
        return None

    def close(self) -> None:
        to_close: list[Any] = []
        with self._lock:
            to_close.extend(self._mdx_readers.values())
            self._mdx_readers.clear()
            for rlist in self._mdd_readers.values():
                to_close.extend(rlist)
            self._mdd_readers.clear()
        for r in to_close:
            self._close_quietly(r)
