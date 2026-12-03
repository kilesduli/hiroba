"""SQLite storage and query engine for Yomitan v1/v3 and direct-read MDX dictionaries."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Iterable

from hiroba.models import DictionaryInfo, FrequencyEntry, PitchAccentEntry
from hiroba.yomitan.furigana import get_downstep_position, katakana_to_hiragana
from hiroba.yomitan.importer import import_yomitan_zip

_INT_RE = re.compile(r"\d+")
_SQL_CHUNK = 500


def _lang_clause(language: str | None, col: str = "language") -> tuple[str, list[Any]]:
    lang_filter = (language or "").strip().lower()
    if lang_filter in ("ja", "en"):
        return f" AND {col} IN (?, 'all')", [lang_filter]
    return "", []


def _normalize_int_list(value: Any) -> list[int]:
    if isinstance(value, int):
        return [value]
    if isinstance(value, list):
        return [int(v) for v in value if isinstance(v, (int, float))]
    return []


def _parse_frequency_payload(
    data: Any,
    default_reading: str = "",
) -> tuple[str, str, int | None]:
    """Parse Yomitan term_meta_bank 'freq' payload into (reading, display_value, int_value)."""
    reading = default_reading
    payload = data
    if isinstance(payload, dict) and "frequency" in payload:
        r = payload.get("reading")
        if isinstance(r, str):
            reading = r
        payload = payload["frequency"]

    if isinstance(payload, (int, float)):
        ival = int(payload)
        return reading, str(ival), ival

    if isinstance(payload, str):
        m = _INT_RE.search(payload)
        ival = int(m.group(0)) if m else None
        return reading, payload, ival

    if isinstance(payload, dict):
        raw_val = payload.get("value")
        ival = int(raw_val) if isinstance(raw_val, (int, float)) else None
        disp = payload.get("displayValue")
        if isinstance(disp, str) and disp:
            display_value = disp
        elif ival is not None:
            display_value = str(ival)
        else:
            display_value = ""
        return reading, display_value, ival

    return reading, str(payload), None


class DictionaryDatabase:
    """Thread-safe SQLite database storing imported Yomitan dictionaries and MDX registrations."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed: bool = False
        self._mutation_version: int = 0

        from hiroba.dictionaries.sources import MdxDictionarySource

        self.mdx_source = MdxDictionarySource(
            list_enabled_mdx=self._list_enabled_mdx_metadata,
            get_mutation_version=lambda: self._mutation_version,
            is_mdx_registered=self._is_mdx_registered,
            is_mdx_path_registered=self._is_mdx_path_registered,
        )
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA temp_store=MEMORY;")

            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS dictionaries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    revision TEXT NOT NULL DEFAULT '',
                    format_version INTEGER NOT NULL DEFAULT 3,
                    author TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL DEFAULT 0,
                    term_count INTEGER NOT NULL DEFAULT 0,
                    meta_count INTEGER NOT NULL DEFAULT 0,
                    source_type TEXT NOT NULL DEFAULT 'yomitan',
                    source_path TEXT NOT NULL DEFAULT '',
                    language TEXT NOT NULL DEFAULT 'all',
                    imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS terms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dict_id INTEGER NOT NULL REFERENCES dictionaries(id) ON DELETE CASCADE,
                    expression TEXT NOT NULL,
                    reading TEXT NOT NULL,
                    expression_hira TEXT NOT NULL,
                    reading_hira TEXT NOT NULL,
                    definition_tags TEXT NOT NULL DEFAULT '',
                    rules TEXT NOT NULL DEFAULT '',
                    score INTEGER NOT NULL DEFAULT 0,
                    glossary_json TEXT NOT NULL,
                    sequence INTEGER NOT NULL DEFAULT 0,
                    term_tags TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS term_meta (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dict_id INTEGER NOT NULL REFERENCES dictionaries(id) ON DELETE CASCADE,
                    expression TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    reading TEXT NOT NULL DEFAULT '',
                    data_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dict_id INTEGER NOT NULL REFERENCES dictionaries(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    score INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_terms_expression ON terms(expression);
                CREATE INDEX IF NOT EXISTS idx_terms_reading ON terms(reading);
                CREATE INDEX IF NOT EXISTS idx_terms_expr_hira ON terms(expression_hira);
                CREATE INDEX IF NOT EXISTS idx_terms_read_hira ON terms(reading_hira);
                CREATE INDEX IF NOT EXISTS idx_terms_dict_id ON terms(dict_id);
                CREATE INDEX IF NOT EXISTS idx_term_meta_expr_mode ON term_meta(expression, mode);
                CREATE INDEX IF NOT EXISTS idx_term_meta_dict_id ON term_meta(dict_id);
                CREATE INDEX IF NOT EXISTS idx_tags_dict_name ON tags(dict_id, name);
                """
            )
            # Safe migration for databases created before MDX support
            cols = {
                row["name"]
                for row in cur.execute("PRAGMA table_info(dictionaries)").fetchall()
            }
            if "source_type" not in cols:
                cur.execute(
                    "ALTER TABLE dictionaries ADD COLUMN source_type TEXT NOT NULL DEFAULT 'yomitan'"
                )
            if "source_path" not in cols:
                cur.execute(
                    "ALTER TABLE dictionaries ADD COLUMN source_path TEXT NOT NULL DEFAULT ''"
                )
            if "language" not in cols:
                cur.execute(
                    "ALTER TABLE dictionaries ADD COLUMN language TEXT NOT NULL DEFAULT 'all'"
                )
                self._backfill_dictionary_languages(cur)
            self._conn.commit()

    def _backfill_dictionary_languages(self, cur: sqlite3.Cursor) -> None:
        """Auto-classify existing dictionaries during one-time migration to language column."""
        from hiroba.language import infer_dictionary_language

        rows = cur.execute(
            "SELECT id, title, description, source_type, source_path FROM dictionaries"
        ).fetchall()
        for row in rows:
            dict_id = int(row["id"])
            src_type = str(row["source_type"] or "yomitan")
            samples: list[str] = []
            if src_type == "yomitan":
                sample_rows = cur.execute(
                    "SELECT expression FROM terms WHERE dict_id = ? LIMIT 60",
                    (dict_id,),
                ).fetchall()
                samples = [str(r["expression"]) for r in sample_rows]
            lang = infer_dictionary_language(
                str(row["title"] or ""),
                description=str(row["description"] or ""),
                source_path=str(row["source_path"] or ""),
                source_type=src_type,
                sample_expressions=samples,
            )
            cur.execute(
                "UPDATE dictionaries SET language = ? WHERE id = ?",
                (lang, dict_id),
            )

    def __enter__(self) -> "DictionaryDatabase":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._conn.close()
        self.mdx_source.close()

    # ------------------------------------------------------------------
    # Narrow metadata callbacks used by MdxDictionarySource
    # ------------------------------------------------------------------

    def _list_enabled_mdx_metadata(
        self,
        language: str | None = None,
    ) -> list[tuple[int, str, int, str]]:
        lang_sql, lang_params = _lang_clause(language, col="language")
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                f"""
                SELECT id, title, priority, source_path
                FROM dictionaries
                WHERE enabled = 1 AND source_type = 'mdx' AND source_path != ''{lang_sql}
                ORDER BY priority ASC, id ASC
                """,
                lang_params,
            ).fetchall()
        return [
            (int(r["id"]), str(r["title"]), int(r["priority"]), str(r["source_path"]))
            for r in rows
        ]

    def _is_mdx_registered(self, dict_id: int, source_path: str) -> bool:
        with self._lock:
            if self._closed:
                return False
            row = self._conn.execute(
                """
                SELECT 1 FROM dictionaries
                WHERE id = ? AND source_type = 'mdx' AND source_path = ?
                """,
                (dict_id, source_path),
            ).fetchone()
            return row is not None

    def _is_mdx_path_registered(self, resolved_path: str) -> bool:
        with self._lock:
            if self._closed:
                return False
            rows = self._conn.execute(
                "SELECT source_path FROM dictionaries WHERE source_type = 'mdx' AND source_path != ''"
            ).fetchall()
        for r in rows:
            sp = str(r["source_path"] or "")
            if sp == resolved_path:
                return True
            try:
                if str(Path(sp).resolve()) == resolved_path:
                    return True
            except OSError:
                continue
        return False

    # ------------------------------------------------------------------
    # Dictionary metadata CRUD
    # ------------------------------------------------------------------

    def _row_to_dict_info(self, row: sqlite3.Row) -> DictionaryInfo:
        from hiroba.language import normalize_dictionary_language

        keys = row.keys()
        return DictionaryInfo(
            id=int(row["id"]),
            title=str(row["title"]),
            revision=str(row["revision"]),
            format_version=int(row["format_version"]),
            author=str(row["author"]),
            description=str(row["description"]),
            enabled=bool(row["enabled"]),
            priority=int(row["priority"]),
            term_count=int(row["term_count"]),
            meta_count=int(row["meta_count"]),
            source_type=str(row["source_type"]) if "source_type" in keys else "yomitan",
            source_path=str(row["source_path"]) if "source_path" in keys else "",
            language=normalize_dictionary_language(str(row["language"])) if "language" in keys else "all",
        )

    def _fetch_dictionary_info_locked(self, dict_id: int) -> DictionaryInfo:
        row_out = self._conn.execute(
            """
            SELECT id, title, revision, format_version, author, description,
                   enabled, priority, term_count, meta_count,
                   source_type, source_path, language
            FROM dictionaries
            WHERE id = ?
            """,
            (dict_id,),
        ).fetchone()
        return self._row_to_dict_info(row_out)

    def list_dictionaries(self) -> list[DictionaryInfo]:
        """Return all imported Yomitan and direct-read MDX dictionaries ordered by priority ascending."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, title, revision, format_version, author, description,
                       enabled, priority, term_count, meta_count,
                       source_type, source_path, language
                FROM dictionaries
                ORDER BY priority ASC, id ASC
                """
            ).fetchall()
            return [self._row_to_dict_info(r) for r in rows]

    @property
    def mutation_version(self) -> int:
        """Monotonic counter incremented whenever dictionaries are imported, toggled, reordered, or deleted."""
        return self._mutation_version

    def set_enabled(self, dict_id: int, enabled: bool) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE dictionaries SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, dict_id),
            )
            self._conn.commit()
            self._mutation_version += 1

    def set_priority(self, dict_id: int, priority: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE dictionaries SET priority = ? WHERE id = ?",
                (int(priority), dict_id),
            )
            self._conn.commit()
            self._mutation_version += 1

    def set_priorities(self, ordered_ids: list[int]) -> None:
        """Update dictionary priorities (0, 1, 2, ...) in a single transaction and version bump."""
        unique_ids = list(dict.fromkeys(int(d) for d in ordered_ids))
        if not unique_ids:
            return
        with self._lock:
            with self._conn:
                self._conn.executemany(
                    "UPDATE dictionaries SET priority = ? WHERE id = ?",
                    [(idx, dict_id) for idx, dict_id in enumerate(unique_ids)],
                )
            self._mutation_version += 1

    def set_language(self, dict_id: int, language: str) -> None:
        """Assign dictionary language bucket (``'ja'``, ``'en'``, or ``'all'``)."""
        from hiroba.language import normalize_dictionary_language

        norm = normalize_dictionary_language(language)
        with self._lock:
            self._conn.execute(
                "UPDATE dictionaries SET language = ? WHERE id = ?",
                (norm, dict_id),
            )
            self._conn.commit()
            self._mutation_version += 1

    def delete_dictionary(self, dict_id: int) -> None:
        with self._lock:
            src_row = self._conn.execute(
                "SELECT source_path FROM dictionaries WHERE id = ?",
                (dict_id,),
            ).fetchone()
            src_path = str(src_row["source_path"] or "") if src_row else ""
            with self._conn:
                self._conn.execute("DELETE FROM terms WHERE dict_id = ?", (dict_id,))
                self._conn.execute("DELETE FROM term_meta WHERE dict_id = ?", (dict_id,))
                self._conn.execute("DELETE FROM tags WHERE dict_id = ?", (dict_id,))
                self._conn.execute("DELETE FROM dictionaries WHERE id = ?", (dict_id,))
            self._mutation_version += 1
        self.mdx_source.evict_dictionary(dict_id, src_path)

    # ------------------------------------------------------------------
    # MDX registration & resource delegation
    # ------------------------------------------------------------------

    def add_mdx(
        self,
        mdx_path: Path | str,
        progress_cb: Callable[[float, str], None] | None = None,
        *,
        language: str | None = None,
    ) -> DictionaryInfo:
        """Register a local MDict (.mdx) file for direct on-demand reading without duplicating entries."""
        from hiroba.language import infer_dictionary_language, normalize_dictionary_language
        from hiroba.mdx.reader import MDXReader

        path = Path(mdx_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"MDX file not found: {path}")

        def report(pct: float, msg: str) -> None:
            if progress_cb is not None:
                progress_cb(max(0.0, min(1.0, pct)), msg)

        report(0.15, f"正在索引 MDX 文件: {path.name}...")
        reader = MDXReader(path)
        meta = reader.metadata
        report(0.85, f"正在注册 {meta.title} ({meta.entry_count:,} 词条)...")

        if language is not None:
            inferred_lang = normalize_dictionary_language(language)
        else:
            samples = reader.sample_headwords(60) if hasattr(reader, "sample_headwords") else []
            inferred_lang = infer_dictionary_language(
                meta.title,
                description=meta.description,
                source_path=str(path),
                source_type="mdx",
                sample_expressions=samples,
            )

        with self._lock:
            with self._conn:
                # Replace existing registration for the same MDX path if re-added
                existing = self._conn.execute(
                    "SELECT id, language FROM dictionaries WHERE source_type = 'mdx' AND source_path = ?",
                    (str(path),),
                ).fetchone()
                if existing is not None:
                    dict_id = int(existing["id"])
                    eff_lang = (
                        normalize_dictionary_language(language)
                        if language is not None
                        else (
                            normalize_dictionary_language(str(existing["language"]))
                            if str(existing["language"] or "") in ("ja", "en")
                            else inferred_lang
                        )
                    )
                    self._conn.execute(
                        """
                        UPDATE dictionaries
                        SET title = ?, revision = ?, format_version = ?, description = ?,
                            term_count = ?, enabled = 1, language = ?
                        WHERE id = ?
                        """,
                        (
                            meta.title,
                            f"MDX v{meta.version:g}",
                            int(meta.version),
                            meta.description,
                            meta.entry_count,
                            eff_lang,
                            dict_id,
                        ),
                    )
                else:
                    row_pri = self._conn.execute(
                        "SELECT COALESCE(MAX(priority), -1) + 1 FROM dictionaries"
                    ).fetchone()
                    next_priority = int(row_pri[0]) if row_pri else 0
                    cur = self._conn.execute(
                        """
                        INSERT INTO dictionaries (
                            title, revision, format_version, author, description,
                            enabled, priority, term_count, meta_count,
                            source_type, source_path, language
                        ) VALUES (?, ?, ?, '', ?, 1, ?, ?, 0, 'mdx', ?, ?)
                        """,
                        (
                            meta.title,
                            f"MDX v{meta.version:g}",
                            int(meta.version),
                            meta.description,
                            next_priority,
                            meta.entry_count,
                            str(path),
                            inferred_lang,
                        ),
                    )
                    dict_id = int(cur.lastrowid)

                self._mutation_version += 1
                info = self._fetch_dictionary_info_locked(dict_id)

        self.mdx_source.register_reader(dict_id, reader, source_path=str(path))
        report(1.0, f"已直接挂载 MDX: {meta.title} ({meta.entry_count:,} 词条)")
        return info

    def scan_mdx_directory(
        self,
        folder: Path | str,
        *,
        recursive: bool = True,
        progress_cb: Callable[[float, str], None] | None = None,
    ) -> tuple[list[DictionaryInfo], list[tuple[str, str]]]:
        """Recursively scan a folder for .mdx files and mount them by path (no data duplication)."""
        root = Path(folder).expanduser().resolve()
        if not root.is_dir():
            raise NotADirectoryError(f"词典目录不存在: {root}")

        def report(pct: float, msg: str) -> None:
            if progress_cb is not None:
                progress_cb(max(0.0, min(1.0, pct)), msg)

        report(0.05, f"正在扫描目录: {root.name}...")
        iterator = root.rglob("*") if recursive else root.iterdir()
        mdx_files = sorted(
            p for p in iterator if p.is_file() and p.suffix.lower() == ".mdx"
        )

        if not mdx_files:
            report(1.0, f"目录 {root.name} 中未找到 .mdx 文件")
            return [], []

        mounted: list[DictionaryInfo] = []
        errors: list[tuple[str, str]] = []
        total = len(mdx_files)

        for idx, mdx_path in enumerate(mdx_files):
            base_pct = 0.05 + 0.9 * (idx / total)
            report(base_pct, f"挂载 ({idx + 1}/{total}): {mdx_path.name}...")
            try:
                info = self.add_mdx(mdx_path)
                mounted.append(info)
            except Exception as exc:  # noqa: BLE001
                errors.append((str(mdx_path), str(exc)))

        report(1.0, f"扫描完成：挂载 {len(mounted)} 本 MDX 词典")
        return mounted, errors

    def preload_mdx_readers(self) -> int:
        """Eagerly load compact key-block headers for all enabled MDX dictionaries."""
        return self.mdx_source.preload_mdx_readers()

    def extract_mdx_resource(
        self,
        uri: str,
        dictionary_title: str = "",
    ) -> tuple[bytes, str] | None:
        """Extract binary resource bytes (e.g. MP3 audio) from sibling ``.mdd`` files."""
        return self.mdx_source.extract_resource(uri, dictionary_title=dictionary_title)

    # ------------------------------------------------------------------
    # Yomitan ZIP import (delegates parsing to hiroba.yomitan.importer)
    # ------------------------------------------------------------------

    def _create_pending_yomitan_dictionary(
        self,
        *,
        title: str,
        revision: str,
        format_version: int,
        author: str,
        description: str,
    ) -> int:
        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(priority), -1) + 1 AS next_prio FROM dictionaries"
                ).fetchone()
                next_priority = int(row["next_prio"]) if row else 0
                cur = self._conn.execute(
                    """
                    INSERT INTO dictionaries
                        (title, revision, format_version, author, description, enabled, priority)
                    VALUES (?, ?, ?, ?, ?, 0, ?)
                    """,
                    (title, revision, format_version, author, description, next_priority),
                )
                return int(cur.lastrowid)

    def _insert_tag_rows(self, tag_rows: list[tuple[Any, ...]]) -> None:
        with self._lock:
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT INTO tags (dict_id, name, category, sort_order, notes, score)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    tag_rows,
                )

    def _insert_term_rows(self, batch: list[tuple[Any, ...]]) -> None:
        with self._lock:
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT INTO terms (
                        dict_id, expression, reading, expression_hira, reading_hira,
                        definition_tags, rules, score, glossary_json, sequence, term_tags
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )

    def _insert_term_meta_rows(self, meta_batch: list[tuple[Any, ...]]) -> None:
        with self._lock:
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT INTO term_meta (dict_id, expression, mode, reading, data_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    meta_batch,
                )

    def _finalize_yomitan_dictionary(
        self,
        *,
        dict_id: int,
        term_count: int,
        meta_count: int,
        language: str,
    ) -> DictionaryInfo:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE dictionaries
                    SET enabled = 1, term_count = ?, meta_count = ?, language = ?
                    WHERE id = ?
                    """,
                    (term_count, meta_count, language, dict_id),
                )
            self._mutation_version += 1
            return self._fetch_dictionary_info_locked(dict_id)

    def import_zip(
        self,
        zip_path: Path | str,
        progress_cb: Callable[[float, str], None] | None = None,
    ) -> DictionaryInfo:
        """Import a Yomitan v1/v2/v3 dictionary ZIP archive into SQLite."""
        return import_yomitan_zip(self, zip_path, progress_cb=progress_cb)

    # ------------------------------------------------------------------
    # Query methods used by YomitanLookupEngine
    # ------------------------------------------------------------------

    def find_terms_by_expressions(
        self,
        expressions: Iterable[str],
        *,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        """Batch-fetch terms matching any expression in enabled Yomitan and MDX dictionaries."""
        unique = list(dict.fromkeys(e for e in expressions if e))
        if not unique:
            return []

        lang_sql, lang_params = _lang_clause(language, col="d.language")
        effective_lang = lang_params[0] if lang_params else None

        results: list[dict[str, Any]] = []
        with self._lock:
            for i in range(0, len(unique), _SQL_CHUNK):
                chunk = unique[i : i + _SQL_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT t.id, t.dict_id, d.title AS dict_title, d.priority AS dict_priority,
                           t.expression, t.reading, t.definition_tags, t.rules,
                           t.score, t.glossary_json, t.sequence, t.term_tags
                    FROM terms t
                    JOIN dictionaries d ON d.id = t.dict_id
                    WHERE d.enabled = 1{lang_sql}
                      AND t.expression IN ({placeholders})
                    ORDER BY d.priority ASC, t.score DESC, t.sequence ASC, t.id ASC
                    """,
                    [*lang_params, *chunk],
                ).fetchall()
                results.extend(dict(r) for r in rows)

        mdx_rows = self.mdx_source.find_terms_by_expressions(
            unique,
            language=effective_lang,
        )
        if mdx_rows:
            results.extend(mdx_rows)
        if mdx_rows or len(unique) > _SQL_CHUNK:
            results.sort(
                key=lambda r: (
                    int(r["dict_priority"]),
                    -int(r["score"]),
                    int(r["sequence"]),
                    int(r["id"]),
                )
            )
        return results

    def find_terms_by_readings(
        self,
        readings_hira: Iterable[str],
        *,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        """Batch-fetch terms matching normalized hiragana reading or expression."""
        unique = list(dict.fromkeys(r for r in readings_hira if r))
        if not unique:
            return []

        lang_sql, lang_params = _lang_clause(language, col="d.language")
        effective_lang = lang_params[0] if lang_params else None

        results: list[dict[str, Any]] = []
        with self._lock:
            for i in range(0, len(unique), _SQL_CHUNK):
                chunk = unique[i : i + _SQL_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT t.id, t.dict_id, d.title AS dict_title, d.priority AS dict_priority,
                           t.expression, t.reading, t.definition_tags, t.rules,
                           t.score, t.glossary_json, t.sequence, t.term_tags
                    FROM terms t
                    JOIN dictionaries d ON d.id = t.dict_id
                    WHERE d.enabled = 1{lang_sql}
                      AND (t.reading_hira IN ({placeholders}) OR t.expression_hira IN ({placeholders}))
                    ORDER BY d.priority ASC, t.score DESC, t.sequence ASC, t.id ASC
                    """,
                    [*lang_params, *chunk, *chunk],
                ).fetchall()
                results.extend(dict(r) for r in rows)

        mdx_rows = self.mdx_source.find_terms_by_readings(
            unique,
            language=effective_lang,
        )
        if mdx_rows:
            results.extend(mdx_rows)
        if mdx_rows or len(unique) > _SQL_CHUNK:
            results.sort(
                key=lambda r: (
                    int(r["dict_priority"]),
                    -int(r["score"]),
                    int(r["sequence"]),
                    int(r["id"]),
                )
            )
        return results

    def find_pitch_accents(
        self,
        expression: str,
        reading: str = "",
    ) -> list[PitchAccentEntry]:
        """Fetch pitch accent entries for an expression (optionally filtered by reading)."""
        if not expression:
            return []
        norm_reading = katakana_to_hiragana(reading, keep_prolonged=False) if reading else ""

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT d.title AS dict_title, m.reading, m.data_json
                FROM term_meta m
                JOIN dictionaries d ON d.id = m.dict_id
                WHERE d.enabled = 1 AND m.mode = 'pitch' AND m.expression = ?
                ORDER BY d.priority ASC, m.id ASC
                """,
                (expression,),
            ).fetchall()

        entries: list[PitchAccentEntry] = []
        seen: set[tuple[str, str, int]] = set()
        for row in rows:
            dict_title = str(row["dict_title"])
            try:
                payload = json.loads(row["data_json"])
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            p_reading = str(payload.get("reading", row["reading"] or ""))
            if norm_reading and p_reading:
                if katakana_to_hiragana(p_reading, keep_prolonged=False) != norm_reading:
                    continue

            raw_pitches = payload.get("pitches", [])
            if not isinstance(raw_pitches, list):
                continue
            for p_item in raw_pitches:
                if not isinstance(p_item, dict) or "position" not in p_item:
                    continue
                pos = get_downstep_position(p_item["position"])
                if pos < 0:
                    continue
                dedup_key = (dict_title, p_reading, pos)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                tags_raw = p_item.get("tags", [])
                tags = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
                entries.append(
                    PitchAccentEntry(
                        dictionary=dict_title,
                        reading=p_reading,
                        position=pos,
                        nasal=_normalize_int_list(p_item.get("nasal")),
                        devoice=_normalize_int_list(p_item.get("devoice")),
                        tags=tags,
                    )
                )
        return entries

    def find_frequencies(
        self,
        expression: str,
        reading: str = "",
    ) -> list[FrequencyEntry]:
        """Fetch frequency entries for an expression (optionally filtered by reading)."""
        if not expression:
            return []
        norm_reading = katakana_to_hiragana(reading, keep_prolonged=False) if reading else ""

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT d.title AS dict_title, m.reading, m.data_json
                FROM term_meta m
                JOIN dictionaries d ON d.id = m.dict_id
                WHERE d.enabled = 1 AND m.mode = 'freq' AND m.expression = ?
                ORDER BY d.priority ASC, m.id ASC
                """,
                (expression,),
            ).fetchall()

        entries: list[FrequencyEntry] = []
        for row in rows:
            dict_title = str(row["dict_title"])
            try:
                payload = json.loads(row["data_json"])
            except Exception:
                continue
            f_reading, display_val, int_val = _parse_frequency_payload(
                payload, default_reading=str(row["reading"] or "")
            )
            if norm_reading and f_reading:
                if katakana_to_hiragana(f_reading, keep_prolonged=False) != norm_reading:
                    continue
            if display_val:
                entries.append(
                    FrequencyEntry(
                        dictionary=dict_title,
                        display_value=display_val,
                        value=int_val,
                        reading=f_reading,
                    )
                )
        return entries
