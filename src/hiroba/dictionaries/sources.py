"""Unified DictionarySource protocol abstracting Yomitan SQLite and direct-read MDX sources."""

from __future__ import annotations

from typing import Any, Iterable, Protocol, runtime_checkable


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
    """Adapter exposing DictionaryDatabase's mounted MDX/MDD readers as a DictionarySource."""

    source_type: str = "mdx"

    def __init__(self, db: Any) -> None:
        self._db = db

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
        for dict_id, title, priority, reader in self._db._get_enabled_mdx_sources(language=language):
            seq = 0
            for expr in unique:
                for hit in reader.lookup_exact(expr):
                    results.append(
                        self._db._mdx_hit_to_row(dict_id, title, priority, seq, hit, matched_query=expr)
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
        for dict_id, title, priority, reader in self._db._get_enabled_mdx_sources(language=language):
            seq = 0
            for kana in unique:
                for hit in reader.lookup_by_kana(kana):
                    results.append(
                        self._db._mdx_hit_to_row(dict_id, title, priority, seq, hit, matched_query=kana)
                    )
                    seq += 1
        return results

    def extract_resource(
        self,
        uri: str,
        dictionary_title: str = "",
    ) -> tuple[bytes, str] | None:
        return self._db.extract_mdx_resource(uri, dictionary_title=dictionary_title)

    def close(self) -> None:
        with self._db._lock:
            for r in self._db._mdx_readers.values():
                try:
                    r.close()
                except Exception:
                    pass
            self._db._mdx_readers.clear()
            for rlist in self._db._mdd_readers.values():
                for r in rlist:
                    try:
                        r.close()
                    except Exception:
                        pass
            self._db._mdd_readers.clear()
